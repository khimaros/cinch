BIN := target/debug/cinch
MISE := mise exec --
LEVEL ?= minor
VERSION ?=

.PHONY: all build lint test test-e2e precommit bump clean clean-intermediates

all: build

build:
	$(MISE) cargo build

lint:
	$(MISE) cargo fmt --check
	$(MISE) cargo clippy --all-targets -- -D warnings
	shellcheck src/cinch-host
	$(MISE) ruff check tests/ scripts/
	$(MISE) python3 -m py_compile tests/test_e2e.py tests/test_release_workflow.py scripts/bump.py
	$(MISE) python3 -c 'import pathlib, sys; files = [p for g in ("src/*", "tests/*.py", "scripts/*.py", ".github/workflows/*.yml", "Makefile", "Cargo.toml", "mise.toml", "*.md") for p in pathlib.Path(".").glob(g) if p.is_file()]; bad = [str(p) for p in files if not p.read_bytes().isascii()]; sys.exit("non-ascii: " + ", ".join(bad)) if bad else None'

test: test-e2e

test-e2e: build
	if [ "$$(id -u)" -eq 0 ]; then \
		CINCH_BIN="$(CURDIR)/$(BIN)" $(MISE) python3 -m unittest discover -s tests -v; \
	else \
		CINCH_BIN="$(CURDIR)/$(BIN)" $(MISE) unshare --map-auto --map-root-user python3 -m unittest discover -s tests -v; \
	fi

precommit: lint
	$(MISE) python3 -m unittest tests/test_release_workflow.py -v

bump:
	$(MISE) python3 scripts/bump.py --level "$(LEVEL)" $(if $(VERSION),--version "$(VERSION)")

clean:
	$(MISE) cargo clean
	rm -rf dist .ruff_cache tests/__pycache__ scripts/__pycache__

clean-intermediates:
	rm -rf target/debug target/release/deps target/release/incremental target/release/build \
		target/release/.fingerprint target/release/examples target/release/cinch.d \
		target/.rustc_info.json target/CACHEDIR.TAG .ruff_cache tests/__pycache__ scripts/__pycache__
