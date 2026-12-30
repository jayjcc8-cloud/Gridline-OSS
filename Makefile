.PHONY: init start setup load update-data check

init: setup
	uv run --no-sync gridline init

start: init

setup:
	uv sync --python 3.12 --locked
ifeq ($(origin MARKET),command line)
	uv run --no-sync gridline select-market "$$MARKET"
endif

load: setup
	uv run --no-sync gridline load

update-data:
	./scripts/update-data

check:
	uv run --no-sync python -B -m unittest discover -s tests
