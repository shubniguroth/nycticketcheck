PY    := .venv/bin/python
PIP   := .venv/bin/pip
IMAGE ?= nycticketcheck
TAG   ?= dev

.PHONY: help
help:
	@echo "NYCTicketCheck commands"
	@echo ""
	@echo "  Local (venv):"
	@echo "    make setup           Create .venv, install deps, copy .env.example -> .env"
	@echo "    make check           Print outstanding tickets"
	@echo "    make check-history   Include paid/dismissed tickets"
	@echo "    make check-save      Print + save snapshot to state.json"
	@echo "    make check-notify    Print + email if any outstanding"
	@echo "    make check-cron      Print + save + email ONLY when summons set changes"
	@echo "    make test            Run pytest"
	@echo ""
	@echo "  Docker:"
	@echo "    make docker-build    Build image as $(IMAGE):$(TAG)"
	@echo "    make docker-run      Run image once with .env and ./data volume"
	@echo "    make docker-shell    Open a shell in the built image (for debugging)"
	@echo ""
	@echo "  Misc:"
	@echo "    make freeze          pip freeze of the venv"
	@echo "    make clean           Remove venv and __pycache__"
	@echo "    make distclean       clean + remove state.json and ./data"

# ---------------------------------------------------------------------------
# Local
# ---------------------------------------------------------------------------

.PHONY: setup
setup:
	python3 -m venv .venv
	$(PIP) install --upgrade pip
	$(PIP) install -r requirements.txt
	@if [ ! -f .env ]; then cp .env.example .env && echo "Created .env (edit it before running)"; fi
	@echo ""
	@echo "Setup complete. Edit .env, then: make check"

.PHONY: check check-history check-save check-notify check-cron
check:
	$(PY) check.py
check-history:
	$(PY) check.py --history
check-save:
	$(PY) check.py --save state.json
check-notify:
	$(PY) check.py --notify
check-cron:
	$(PY) check.py --save state.json --notify-on-change

.PHONY: test
test:
	$(PY) -m pytest -v

.PHONY: freeze
freeze:
	$(PIP) freeze

# ---------------------------------------------------------------------------
# Docker
# ---------------------------------------------------------------------------

.PHONY: docker-build
docker-build:
	docker build -t $(IMAGE):$(TAG) .

.PHONY: docker-run
docker-run:
	mkdir -p data
	docker run --rm \
		--env-file .env \
		-v $(PWD)/data:/data \
		$(IMAGE):$(TAG)

.PHONY: docker-shell
docker-shell:
	docker run --rm -it \
		--entrypoint /bin/sh \
		--env-file .env \
		-v $(PWD)/data:/data \
		$(IMAGE):$(TAG)

# ---------------------------------------------------------------------------
# Cleanup
# ---------------------------------------------------------------------------

.PHONY: clean distclean
clean:
	rm -rf .venv __pycache__ */__pycache__ .pytest_cache
distclean: clean
	rm -f state.json
	rm -rf data
