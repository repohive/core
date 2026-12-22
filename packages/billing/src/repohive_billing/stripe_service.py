from __future__ import annotations

from collections.abc import Mapping
from uuid import UUID

import stripe
from repohive_contracts.api import BillingCheckout
from repohive_contracts.core import Plan
from repohive_db.models import Tenant
from repohive_db.session import Database
from sqlalchemy import select

from .plans import self_hosted


class BillingPriceError(RuntimeError):
    """The selected price cannot be mapped to a single configured tier."""


class StripeBillingService:
    def __init__(
        self,
        database: Database,
        prices: Mapping[Plan, str],
        *,
        api_key: str | None = None,
        webhook_secret: str | None = None,
        dashboard_url: str,
        is_self_hosted: bool | None = None,
    ) -> None:
        self.db, self.prices, self.webhook_secret = database, dict(prices), webhook_secret
        self.dashboard_url = dashboard_url.rstrip("/")
        self.client = None
        if not (self_hosted() if is_self_hosted is None else is_self_hosted):
            if not api_key:
                raise ValueError("A Stripe API key is required in cloud mode")
            self.client = stripe.StripeClient(api_key)

    def _plan_for_price(self, price_id: str) -> Plan | None:
        # Reconcile only the selected price. An unrelated, unconfigured tier
        # must not block a valid checkout or an existing subscription.
        matches = [
            plan for plan, value in self.prices.items() if value.strip() == price_id.strip()
        ]
        if not matches:
            return None
        if (
            len(matches) != 1
            or self.prices[matches[0]] != price_id
            or not price_id
            or any(c.isspace() for c in price_id)
        ):
            raise BillingPriceError("Invalid billing price configuration")
        return matches[0]

    async def checkout(self, tenant_id: UUID, plan: Plan, request_id: UUID) -> BillingCheckout:
        if self.client is None:
            return BillingCheckout(self_hosted=True, url=None)
        if plan == Plan.FREE or plan not in self.prices:
            raise ValueError("No checkout price configured for plan")
        price_id = self.prices[plan]
        if self._plan_for_price(price_id) != plan:
            raise BillingPriceError("Invalid billing price configuration")
        async with self.db.tenant_session(tenant_id) as session:
            tenant = (
                await session.scalars(
                    select(Tenant).where(Tenant.id == tenant_id).with_for_update()
                )
            ).one()
            if tenant.stripe_subscription_id:
                raise ValueError("Manage the current subscription through the billing portal")
            metadata = {"tenant_id": str(tenant_id)}
            customer_id = tenant.stripe_customer_id
            if not customer_id:
                customer = await self.client.v1.customers.create_async(
                    {"metadata": metadata}, options={"idempotency_key": f"customer/{tenant_id}"}
                )
                customer_id = customer.id
                tenant.stripe_customer_id = customer_id
            checkout = await self.client.v1.checkout.sessions.create_async(
                {
                    "customer": customer_id,
                    "mode": "subscription",
                    "line_items": [{"price": price_id, "quantity": 1}],
                    "subscription_data": {"metadata": metadata},
                    "client_reference_id": str(tenant_id),
                    "success_url": self.dashboard_url + "/billing?checkout=success",
                    "cancel_url": self.dashboard_url + "/billing",
                },
                options={"idempotency_key": f"checkout/{tenant_id}/{request_id}"},
            )
            return BillingCheckout(url=checkout.url, session_id=checkout.id)

    async def portal(self, tenant_id: UUID) -> str | None:
        if self.client is None:
            return None
        async with self.db.tenant_session(tenant_id) as session:
            tenant = await session.get(Tenant, tenant_id)
            if not tenant or not tenant.stripe_customer_id:
                raise ValueError("Tenant has no billing customer")
            portal = await self.client.v1.billing_portal.sessions.create_async(
                {
                    "customer": tenant.stripe_customer_id,
                    "return_url": self.dashboard_url + "/billing",
                }
            )
            return portal.url

    def verify_webhook(self, body: bytes, signature: str) -> stripe.Event:
        if not self.webhook_secret:
            raise ValueError("Stripe webhook secret required")
        return stripe.Webhook.construct_event(body, signature, self.webhook_secret)

    async def sync_webhook(self, body: bytes, signature: str) -> None:
        if self.client is None:
            return
        event = self.verify_webhook(body, signature)
        if event.type not in {
            "customer.subscription.created",
            "customer.subscription.updated",
            "customer.subscription.deleted",
        }:
            return
        subscription = event.data.object
        tenant_id = UUID(subscription.metadata["tenant_id"])
        async with self.db.tenant_session(tenant_id) as session:
            tenant = (
                await session.scalars(
                    select(Tenant).where(Tenant.id == tenant_id).with_for_update()
                )
            ).one()
            customer_id = tenant.stripe_customer_id
            if not customer_id or subscription.customer != customer_id:
                raise PermissionError("Subscription customer mismatch")
            # Reconcile live subscriptions under the tenant lock, including replayed/out-of-order events.
            subscriptions = self.client.v1.subscriptions.list_async(
                {"customer": customer_id, "status": "all", "limit": 100}
            )
            current = []
            async for sub in (await subscriptions).auto_paging_iter():
                if sub.status in {"trialing", "active"} and getattr(
                    sub.metadata, "tenant_id", None
                ) == str(tenant_id):
                    for item in sub["items"]["data"]:
                        plan = self._plan_for_price(item.price.id)
                        if plan is not None:
                            current.append((list(Plan).index(plan), plan, sub.id))
            _, tenant.plan, tenant.stripe_subscription_id = max(
                current, default=(0, Plan.FREE, None)
            )
