PORT ?= 8097
PYTHON ?= python3

.PHONY: dev install collect stop-collect process

.venv/bin/python:
	$(PYTHON) -m venv .venv

.venv/.installed: requirements.txt .venv/bin/python
	.venv/bin/python -m pip install -r requirements.txt
	@touch .venv/.installed

install: .venv/.installed

dev: install
	.venv/bin/python -m uvicorn app:app --host 127.0.0.1 --port $(PORT) --reload

collect: install
	.venv/bin/python collector_service.py

stop-collect:
	@if test -f data/collector.pid; then \
	  pid=$$(cat data/collector.pid); kill $$pid; \
	  while test -f data/collector.pid; do sleep 0.1; done; \
	fi

process:
	.venv/bin/python collector_service.py status
