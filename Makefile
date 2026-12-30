.PHONY: init start setup load update-data check web web-build

init: setup
	uv run --no-sync gridline init

start: init

web-build:
	uv sync --python 3.12 --locked --extra web
	pnpm --dir web install --frozen-lockfile
	pnpm --dir web build

web: web-build
	uv run --no-sync gridline web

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
