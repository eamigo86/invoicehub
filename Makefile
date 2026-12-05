# Development shortcuts. Run make (or make help) to list them with what each one does.
.DEFAULT_GOAL := help
.PHONY: help up stop down restart ps logs demo superuser shell dbshell \
	install hooks db migrations migrate schema \
	lint format typecheck migrations-check test isolation evals check

# Service for make logs; empty means every service.
SERVICE ?=

##@ Help

help: ## List the available commands with what each one does
	@awk 'BEGIN {FS = ":.*## "} /^##@ / {printf "\n%s\n", substr($$0, 5)} /^[a-zA-Z_-]+:.*## / {printf "  %-18s %s\n", $$1, $$2}' $(MAKEFILE_LIST)
	@echo

##@ Run the stack (Docker)

# The containers run as uid 1000 and write uploads and PDFs into the bind-mounted media
# directory, which may belong to another user on Linux (CI runners use uid 1001). The web
# service migrates before it reports healthy.
up: ## Build and start every service (web, worker, MCP, PostgreSQL, Redis, Mailpit), wait until healthy and print the URLs
	mkdir -p media && chmod a+rwx media
	docker compose up -d --build --wait
	@echo "Web:     http://$$(docker compose port web 8000)"
	@echo "MCP:     http://$$(docker compose port mcp 8000)/mcp"
	@echo "Mailpit: http://$$(docker compose port mailpit 8025)"

stop: ## Stop every service; containers and data stay, so make up resumes where you left off
	docker compose stop

down: ## Remove the containers and the network; the database volume is kept
	docker compose down

restart: ## Restart web, worker and MCP to load code changes (the worker does not reload on its own)
	docker compose restart web worker mcp

ps: ## Show the state and published ports of every service
	docker compose ps

logs: ## Follow the logs of every service, or of one with SERVICE=worker
	docker compose logs -f --tail=100 $(SERVICE)

# Running it again finishes an interrupted demo or prints the result again.
demo: up ## Start the stack and seed a demo company whose bank statement the worker reconciles; prints the links and the demo login
	docker compose exec -T web python manage.py seed_demo

superuser: ## Create an admin user in the running stack (asks for the email and password)
	docker compose exec web python manage.py createsuperuser

shell: ## Open a Django shell inside the web container
	docker compose exec web python manage.py shell

dbshell: ## Open psql on the dev database as the postgres superuser, which sees every tenant's rows
	docker compose exec postgres psql -U postgres -d invoicehub

##@ Develop on the host (uv)

install: ## Install the Python dependencies into .venv (copy .env.example to .env first)
	uv sync

hooks: ## Install the pre-commit hooks, so lint, format and mypy run on every commit
	uv run pre-commit install

db: ## Start only PostgreSQL and Redis, which the tests and host-side commands need
	docker compose up -d --wait postgres redis

migrations: ## Create the migrations for your model changes
	uv run python manage.py makemigrations

migrate: db ## Apply the migrations to the dev database (the web container also does it when it starts)
	uv run python manage.py migrate

# The final newline is added for pre-commit's end-of-file fixer. A test fails when the schema is
# stale, and CI compares it with the base branch to refuse breaking changes.
schema: ## Regenerate the committed GraphQL schema (schema.graphql)
	uv run python manage.py graphql_schema --out schema.graphql && echo >> schema.graphql

##@ Checks

lint: ## Check style and formatting with ruff, without changing any file
	uv run ruff check .
	uv run ruff format --check .

format: ## Fix what ruff can fix and reformat the code
	uv run ruff check --fix .
	uv run ruff format .

typecheck: ## Type-check the code with mypy
	uv run mypy .

migrations-check: ## Fail if a model change has no migration
	uv run python manage.py makemigrations --check

test: db ## Run the full test suite with coverage (starts PostgreSQL and Redis if they are stopped)
	uv run pytest --cov

isolation: db ## Run only the tenant isolation suite
	uv run pytest -m isolation

evals: db ## Run the AI evals against OpenRouter for real; needs OPENROUTER_API_KEY in .env and costs money
	uv run pytest -m eval

check: lint typecheck migrations-check test ## Run every check required before a task is done: lint, mypy, migrations and tests
