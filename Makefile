.PHONY: install lint test openapi web-build up down migrate sandbox-image

install:
	uv sync --all-packages --dev
	cd apps/web && pnpm install

lint:
	uv run ruff check .
	cd apps/web && pnpm exec tsc --noEmit

test:
	uv run pytest -q

openapi:
	uv run python -m repohive_api.export_openapi
	cd apps/web && pnpm run gen:api

web-build:
	cd apps/web && pnpm build

migrate:
	cd packages/db && uv run alembic upgrade head

sandbox-image:
	docker build -f infra/docker/Dockerfile.sandbox -t repohive/sandbox:latest .

up:
	docker compose up --build -d

down:
	docker compose down
