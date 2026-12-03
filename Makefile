BIN := target/debug/cinch
MISE := mise exec --

.PHONY: all build test test-e2e precommit clean

all: build

build:
	$(MISE) cargo build

test: test-e2e

test-e2e: build
	if [ "$$(id -u)" -eq 0 ]; then \
		CINCH_BIN="$(CURDIR)/$(BIN)" $(MISE) python3 -m unittest discover -s tests -v; \
	else \
		CINCH_BIN="$(CURDIR)/$(BIN)" $(MISE) unshare --map-auto --map-root-user python3 -m unittest discover -s tests -v; \
	fi

precommit:
	$(MISE) cargo fmt --check
	$(MISE) cargo clippy --all-targets -- -D warnings
	shellcheck src/cinch-host
	$(MISE) ruff check tests/test_e2e.py
	$(MISE) python3 -m py_compile tests/test_e2e.py
	$(MISE) python3 -c 'import pathlib, sys; files = [p for g in ("src/*", "tests/*.py", "Makefile", "Cargo.toml", "mise.toml", "*.md") for p in pathlib.Path(".").glob(g) if p.is_file()]; bad = [str(p) for p in files if not p.read_bytes().isascii()]; sys.exit("non-ascii: " + ", ".join(bad)) if bad else None'

clean:
	$(MISE) cargo clean
