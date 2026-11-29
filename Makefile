SHELL := /bin/bash
COMPOSE = MFG_ENV_FILE=../.env docker compose --project-directory deploy --env-file .env -f deploy/compose.yml
PY = $(CURDIR)/.venv/bin

.PHONY: dev-up dev-down test lint migrate fmt frontend-check
dev-up: deploy/secrets/tls/fullchain.pem deploy/secrets/dev-release-public.pem
	$(COMPOSE) build api web fake-feishu
	$(COMPOSE) up -d --wait postgres
	$(COMPOSE) run --rm --no-deps api alembic upgrade head
	$(COMPOSE) up -d --no-build

deploy/secrets/tls/fullchain.pem:
	mkdir -p deploy/secrets/tls
	umask 077 && openssl req -x509 -newkey rsa:2048 -nodes -days 30 -subj "/CN=localhost" -addext "subjectAltName=DNS:localhost,IP:127.0.0.1" -keyout deploy/secrets/tls/privkey.pem -out $@

deploy/secrets/dev-release-public.pem:
	mkdir -p deploy/secrets
	umask 077 && openssl genpkey -algorithm ED25519 | openssl pkey -pubout -out $@

dev-down:
	$(COMPOSE) down
migrate:
	$(COMPOSE) run --rm api alembic upgrade head
test:
	cd backend && env -u PYTHONPATH PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 $(PY)/pytest -c pyproject.toml -q tests ../fake_feishu/tests
lint:
	$(PY)/ruff check backend fake_feishu
fmt:
	$(PY)/ruff format backend fake_feishu
frontend-check:
	cd frontend && npm run check
