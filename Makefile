# Agentic app builder comparison — entry points. Each target stays tiny by design.

PY := .venv/bin/python
SESSIONS ?=

.PHONY: setup uat analyze clean-logs frontend-chat frontend-voice \
        n8n-up n8n-down dify-up dify-down dify-tools-api langflow-up langflow-down

setup:
	uv venv --python 3.13
	uv pip install -e ".[all,dev]"
	.venv/bin/pre-commit install
	$(PY) -m shared.fixtures

uat:
	$(PY) -m tests.uat_runner --solution $(SOLUTION) $(if $(SESSIONS),--sessions $(SESSIONS))

analyze:
	.venv/bin/jupyter execute analysis/compare.ipynb

build-kb:
	$(PY) scripts/build_kb.py local

clean-logs:
	rm -rf logs/*/

# --- coded solution backends (8101-8108); voice targets land in phases 4-5 ---
pydantic-ai-backend:
	$(PY) -m uvicorn solutions.pydantic_ai.app:app --host 127.0.0.1 --port 8101 --workers 1
langgraph-backend:
	$(PY) -m uvicorn solutions.langgraph.app:app --host 127.0.0.1 --port 8102 --workers 1
strands-backend:
	$(PY) -m uvicorn solutions.strands.app:app --host 127.0.0.1 --port 8103 --workers 1
openai-agents-backend:
	$(PY) -m uvicorn solutions.openai_agents.app:app --host 127.0.0.1 --port 8104 --workers 1
google-adk-backend:
	$(PY) -m uvicorn solutions.google_adk.app:app --host 127.0.0.1 --port 8105 --workers 1
crewai-backend:
	$(PY) -m uvicorn solutions.crewai.app:app --host 127.0.0.1 --port 8106 --workers 1
agent-framework-backend:
	$(PY) -m uvicorn solutions.agent_framework.app:app --host 127.0.0.1 --port 8107 --workers 1
haystack-backend:
	$(PY) -m uvicorn solutions.haystack.app:app --host 127.0.0.1 --port 8108 --workers 1

# --- platform proxies (8109-8112) ---
n8n-backend:
	$(PY) -m uvicorn solutions.n8n.app:app --host 127.0.0.1 --port 8109 --workers 1
dify-backend:
	$(PY) -m uvicorn solutions.dify.app:app --host 127.0.0.1 --port 8110 --workers 1
langflow-backend:
	$(PY) -m uvicorn solutions.langflow.app:app --host 127.0.0.1 --port 8111 --workers 1
falcon-backend:
	$(PY) -m uvicorn solutions.falcon.app:app --host 127.0.0.1 --port 8112 --workers 1

# --- telemetry (local otel-collector; spans -> telemetry/spans.jsonl) ---
otel-up:
	mkdir -p telemetry && docker compose -f platforms/otel/docker-compose.yml up -d
otel-down:
	docker compose -f platforms/otel/docker-compose.yml down
langflow-traces-pull:
	$(PY) -m analysis.telemetry --pull-langflow

# --- platform stacks (docker) ---
n8n-up:
	docker compose -f platforms/n8n/docker-compose.yml up -d
n8n-down:
	docker compose -f platforms/n8n/docker-compose.yml down
dify-up:
	platforms/dify/fetch.sh && docker compose -f platforms/dify/upstream/docker/docker-compose.yaml up -d
dify-down:
	docker compose -f platforms/dify/upstream/docker/docker-compose.yaml down
dify-tools-api:
	$(PY) -m uvicorn solutions.dify.tools_api.main:app --host 0.0.0.0 --port 8078
langflow-up:
	cp data/debtors.json data/objections.md platforms/langflow/riley_data/
	docker compose -f platforms/langflow/docker-compose.yml up -d
langflow-down:
	docker compose -f platforms/langflow/docker-compose.yml down

# --- voice targets (ports = chat port + 100). Native bridges are explicit;
# --- every other slug goes through the shared STT->agent->TTS bridge and
# --- needs its chat backend already running.
openai-agents-backend-voice:
	$(PY) -m solutions.openai_agents.voice
google-adk-backend-voice:
	$(PY) -m solutions.google_adk.voice
strands-backend-voice:
	$(PY) -m solutions.strands.voice
%-backend-voice:
	$(PY) -m shared.voice_bridge --solution $*

# --- frontends ---
frontend-chat:
	docker compose -f frontends/chat/docker-compose.yml up -d
frontend-voice:
	$(PY) -m http.server 8090 -d frontends/voice
