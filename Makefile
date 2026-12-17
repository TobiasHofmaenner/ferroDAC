# ferroDAC dev tasks. `make help` lists targets. Everything python runs through
# `uv run` (the locked .venv from pyproject/uv.lock) — never the system python.
.DEFAULT_GOAL := help
QT := QT_QPA_PLATFORM=offscreen
UV := uv run
# pytest-xdist: one worker process per physical core (`make test PAR=` runs serially,
# `PAR="-n 4"` picks the count); conftest.py schedules -n runs with worksteal.
# Each worker needs about 0.5 GiB of RAM for the full suite (its own QApplication and
# QtWebEngine helpers): on a box several people or agents test on at once, pick a
# smaller count (`PAR="-n 8"`) so memory, and a RAM-backed /tmp, does not run out.
PAR ?= -n auto

.PHONY: help sync test test-core test-ui test-int test-fleet lint lint-baseline bench run hub hub-lock codegen render

help:  ## show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
	  | awk 'BEGIN{FS=":.*?## "}{printf "  \033[36m%-12s\033[0m %s\n", $$1, $$2}'

sync:  ## create/refresh the locked environment (.venv)
	uv sync --all-groups

test:  ## run the whole suite in parallel (data-plane + gRPC + UI, offscreen Qt)
	$(QT) $(UV) pytest $(PAR) -ra

test-core:  ## fast gate: Qt-free data-plane + in-process gRPC e2e
	$(UV) pytest $(PAR) -m "not ui" -ra

test-ui:  ## UI smoke tests only (offscreen Qt)
	$(QT) $(UV) pytest $(PAR) -m ui -ra

test-fleet:  ## opt-in: the mixed fleet (1.4.0-1.4.2 benches) and the arrangement fidelity measurement
	$(QT) $(UV) pytest -m "fleet or fidelity" -ra

test-int:  ## the real-gRPC end-to-end tests only
	$(UV) pytest $(PAR) -m integration -ra

# The lint ratchet (tools/lint_ratchet.py): ruff, pyright and broad-except counts per
# (file, rule) may not grow past tools/baselines/*.json; zero-tolerance codes
# (undefined names, syntax errors, ...) fail at any count. Then tools/check_excepts.py:
# no new silent broad `except` in the exception policy's scope (ferrodac/core/errors.py)
# past tools/baselines/silent_excepts.json. Runs every check even when one fails.
# `--group lint` adds the pinned ruff + pyright to the env.
LINT_CHECKS := ruff pyright excepts

lint:  ## lint ratchet: ruff / pyright / broad-except counts must not grow (CI gate)
	@rc=0; for c in $(LINT_CHECKS); do \
	  $(UV) --group lint python tools/lint_ratchet.py $$c || rc=1; done; \
	$(UV) python tools/check_excepts.py || rc=1; exit $$rc

lint-baseline:  ## re-record the lint baselines after fixing findings (refuses increases)
	@rc=0; for c in $(LINT_CHECKS); do \
	  $(UV) --group lint python tools/lint_ratchet.py $$c --update || rc=1; done; \
	$(UV) python tools/check_excepts.py --update || rc=1; exit $$rc

bench:  ## data-plane benchmarks (saves a baseline; --benchmark-compare for diffs)
	$(UV) pytest benchmarks/ --benchmark-autosave --benchmark-columns=min,median,rounds

render:  ## render panels to /tmp/ferrodac_*.png for visual QA (SCENE=all|waterfall|…)
	$(QT) $(UV) python tools/render.py $(or $(SCENE),all)

run:  ## launch the app
	$(UV) python -m ferrodac

hub:  ## build + run the hub container (from server/)
	cd server && docker compose up -d --build

# The hub image installs server/requirements.txt: GENERATED (never hand-edit) from
# the floors in server/requirements.in, constrained to the app's uv.lock (so the
# hub runs the versions the app is tested with), resolved for the image's Python
# 3.13 on x86_64 Linux and hashed (the Dockerfile installs with --require-hashes).
# Re-run after editing requirements.in or after `uv lock` moves a shared package;
# tests/test_contract_stubs.py fails until you do.
hub-lock:  ## regenerate the hub's hashed server/requirements.txt (from .in + uv.lock)
	mkdir -p build
	uv export --frozen --no-dev --no-emit-project --no-hashes --format requirements-txt > build/app-constraints.txt
	uv pip compile server/requirements.in -c build/app-constraints.txt \
	  --python-version 3.13 --python-platform x86_64-manylinux_2_28 \
	  --generate-hashes --custom-compile-command "make hub-lock" \
	  -o server/requirements.txt

codegen:  ## regenerate the gRPC stubs from the .proto (dockerised protoc)
	sh server/proto/gen.sh
