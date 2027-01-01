from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError, is_cancelled_exception

with workflow.unsafe.imports_passed_through():
    from repohive_contracts.workflow import RunRef


async def execute(name, *args, queue=None, seconds=120, attempts=3, result_type=None):
    return await workflow.execute_activity(
        name,
        args=args,
        task_queue=queue,
        result_type=result_type,
        start_to_close_timeout=timedelta(seconds=seconds),
        schedule_to_close_timeout=timedelta(seconds=seconds * attempts + 60),
        schedule_to_start_timeout=timedelta(seconds=60),
        heartbeat_timeout=timedelta(seconds=30),
        cancellation_type=workflow.ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
        retry_policy=RetryPolicy(
            initial_interval=timedelta(seconds=1),
            maximum_attempts=attempts,
            non_retryable_error_types=["PermissionError", "ValueError", "QualityGateError", "TokenBudgetExceeded"],
        ),
    )


@workflow.defn
class AgentRunWorkflow:
    def __init__(self):
        self.approver: str | None = None

    @workflow.signal
    def approve_write(self, login: str):
        self.approver = login

    @workflow.run
    async def run(self, ref: RunRef) -> str:
        status = "FAILED"
        error_class: str | None = None
        error_message: str | None = None
        try:
            config = await execute("fetch_base_policy", ref)
            queue = config["queue"]
            try:
                handle = await execute(
                    "provision_sandbox_and_clone",
                    ref,
                    queue=queue,
                    seconds=300,
                    attempts=1,
                    result_type=RunRef,
                )
                await execute("run_agent_loop", handle, queue=queue, seconds=1800, attempts=1)
                verified = await execute(
                    "run_verify_commands", handle, queue=queue, seconds=1800, attempts=1
                )
                if verified == "failed":
                    raise ApplicationError("Repository verification failed", non_retryable=True)
            finally:
                await execute("cleanup_sandbox", ref, queue=queue, seconds=60)
            if config["require_approval"]:
                try:
                    await workflow.wait_condition(
                        lambda: bool(self.approver), timeout=timedelta(days=1)
                    )
                except TimeoutError as exc:
                    raise ApplicationError("Write approval expired", non_retryable=True) from exc
            # Comments and reviews have no upstream idempotency key. Do not replay an ambiguous write.
            await execute("execute_write_gate", ref, self.approver, seconds=300, attempts=1)
            status = "DONE"
            return status
        except BaseException as exc:
            if is_cancelled_exception(exc):
                status = "CANCELED"
            else:
                cause = getattr(exc, "cause", None) or exc
                error_class = getattr(cause, "type", None) or type(cause).__name__
                error_message = str(cause)[:1000]
            raise
        finally:
            await execute("record_usage", ref, status, error_class, error_message)
