CONFIG ?= baseline
CONCURRENCY ?= 4
NIMBUS_MODEL ?= qwen2.5:1.5b
MODEL_PROFILE ?= local
BASE_URL ?= http://127.0.0.1:18080
PYTHON ?= python3
OUTPUT ?= artifacts
BASELINE_RUN ?=
CANDIDATE_RUN ?=
RUN_SELECTION = $(if $(BASELINE_RUN),--baseline "$(BASELINE_RUN)") $(if $(CANDIDATE_RUN),--candidate "$(CANDIDATE_RUN)")
COMPOSE = docker compose --profile $(MODEL_PROFILE)

.PHONY: up health seed test integration fault-check warm-model eval load down clean compare release

up:
	CONFIG=$(CONFIG) $(COMPOSE) up -d --build --wait
ifeq ($(MODEL_PROFILE),local)
	$(COMPOSE) exec -T ollama ollama pull $(NIMBUS_MODEL)
endif

health:
	$(PYTHON) -m nimbus.lab --url $(BASE_URL) health

seed:
	$(COMPOSE) exec -T app python -m tools.seed_knowledge

test:
	$(PYTHON) tools/validate_data.py
	$(PYTHON) -m unittest discover -s tests -v

integration:
	$(PYTHON) -m nimbus.lab --url $(BASE_URL) regression --output $(OUTPUT)

warm-model:
	$(COMPOSE) exec -T app python -m tools.prewarm_model

eval: warm-model
	$(PYTHON) -m nimbus.lab --url $(BASE_URL) eval --config $(CONFIG) --output $(OUTPUT) --restart

fault-check:
	$(PYTHON) -m nimbus.lab --url $(BASE_URL) fault-check --output $(OUTPUT)

load: warm-model
	$(PYTHON) -m nimbus.lab --url $(BASE_URL) load --config $(CONFIG) --concurrency $(CONCURRENCY) --output $(OUTPUT)

compare:
	$(PYTHON) -m nimbus.lab compare --output $(OUTPUT) $(RUN_SELECTION)

release:
	$(MAKE) test
	$(MAKE) integration
	$(PYTHON) -m nimbus.lab release-check --output $(OUTPUT) $(RUN_SELECTION)

down:
	$(COMPOSE) down

clean:
	$(COMPOSE) down -v
