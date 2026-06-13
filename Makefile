PYTHON := python3
PIP    := pip3

.PHONY: install-dev lint test seed e2e

install-dev:
	$(PIP) install fastapi "uvicorn[standard]" boto3 pyarrow pyyaml duckdb psycopg2-binary pydantic httpx ruff pytest pytest-asyncio

lint:
	ruff check .

test:
	$(PYTHON) -m pytest tests/unit/ -v

seed:
	env $$(cat .env.local | grep -v '^#' | xargs) $(PYTHON) fixtures/cur_generator.py

e2e:
	$(PYTHON) -m pytest tests/e2e/ -v
