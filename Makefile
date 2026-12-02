# Local developer shortcuts. Requires Python 3.12+ (uv is used if installed, which can fetch 3.12).
PORT ?= 8000
LLM_PROVIDER ?= stub
BIN := .venv/bin

.PHONY: setup run test demo demo-bug demo-agent clean

setup:
	@if [ ! -d .venv ]; then \
	  if command -v uv >/dev/null 2>&1; then uv venv --python 3.12 .venv; \
	  else python3.12 -m venv .venv; fi; \
	fi
	@if command -v uv >/dev/null 2>&1; then uv pip install --python $(BIN)/python -e '.[dev]'; \
	else $(BIN)/pip install -e '.[dev]'; fi
	@[ -f .env ] || echo "No .env needed for the stub provider. To use a model: cp .env.example .env"

# Dashboard with sample runs. Override with e.g. `make run LLM_PROVIDER=openai PORT=9000`.
run:
	AGENTICQA_SEED_SAMPLES=1 AGENTICQA_LLM_PROVIDER=$(LLM_PROVIDER) \
	  $(BIN)/agenticqa serve --host 127.0.0.1 --port $(PORT)

test:
	$(BIN)/pytest tests -q

demo:
	$(BIN)/agenticqa run-local --path demo/inventory-orders-api

demo-bug:
	$(BIN)/agenticqa run-local --path demo/inventory-orders-api --bug

demo-agent:
	$(BIN)/agenticqa run-local --path demo/support-assistant

clean:
	rm -rf .venv data workspaces
