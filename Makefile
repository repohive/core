# Core can be installed, checked and exported without a sibling checkout.
# Set PLATFORM_DIR for an alternate location of the separate Platform repo.
PLATFORM_DIR ?= ../platform
OPENAPI := $(abspath packages/contracts/openapi.json)

.PHONY: install lint test openapi check-platform web-install web-lint web-build web-types up down migrate sandbox-image

install:
	uv sync --locked --all-packages --dev

lint:
	uv run --locked ruff check .
	uv run --locked lint-imports

test:
	uv run --locked pytest -q

openapi:
	uv run --locked python -m repohive_api.export_openapi

check-platform:
	@test -f "$(PLATFORM_DIR)/package.json" || { echo 'Set PLATFORM_DIR to a repohive/platform checkout.' >&2; exit 1; }

web-install: check-platform
	pnpm --dir "$(PLATFORM_DIR)" install --frozen-lockfile

web-lint: check-platform
	pnpm --dir "$(PLATFORM_DIR)" exec tsc --noEmit

web-build: check-platform
	pnpm --dir "$(PLATFORM_DIR)" build

web-types: check-platform openapi
	pnpm --dir "$(PLATFORM_DIR)" run gen:api "$(OPENAPI)"

migrate:
	cd packages/db && uv run alembic upgrade head

sandbox-image:
	docker build -f infra/docker/Dockerfile.sandbox -t repohive/sandbox:latest .

up:
	docker compose up --build -d

down:
	docker compose down
