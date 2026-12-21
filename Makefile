BIN := target/release/cinch
MISE := mise exec --
LEVEL ?= minor
VERSION ?=

.PHONY: all build lint test test-e2e precommit bump release clean clean-intermediates

all: build

build:
	$(MISE) cargo build --release --locked

lint:
	$(MISE) cargo fmt --check
	$(MISE) cargo clippy --all-targets -- -D warnings
	$(MISE) shellcheck src/cinch-host
	$(MISE) ruff check tests/ scripts/
	$(MISE) python3 -m py_compile tests/test_e2e.py tests/test_release_workflow.py scripts/bump.py
	$(MISE) python3 -c 'import pathlib, sys; files = [p for g in ("src/*", "tests/*.py", "scripts/*.py", ".github/workflows/*.yml", ".github/release-notes.md", "Makefile", "Cargo.toml", "mise.toml", "*.md") for p in pathlib.Path(".").glob(g) if p.is_file()]; bad = [str(p) for p in files if not p.read_bytes().isascii()]; sys.exit("non-ascii: " + ", ".join(bad)) if bad else None'

test:
	$(MISE) cargo test --locked
	$(MISE) python3 -m unittest tests/test_release_workflow.py -v

test-e2e: build
	if [ "$$(id -u)" -eq 0 ]; then \
		CINCH_BIN="$(CURDIR)/$(BIN)" $(MISE) python3 -m unittest discover -s tests -v; \
	else \
		CINCH_BIN="$(CURDIR)/$(BIN)" $(MISE) unshare --map-auto --map-root-user python3 -m unittest discover -s tests -v; \
	fi

precommit: lint build test

bump:
	$(MISE) python3 scripts/bump.py --level "$(LEVEL)" $(if $(VERSION),--version "$(VERSION)")

release: build
	ver=$$($(MISE) python3 -c 'import tomllib; print(tomllib.load(open("Cargo.toml", "rb"))["package"]["version"])'); \
	target=$$($(MISE) rustc -vV | awk '/^host:/ { print $$2 }'); \
	name="cinch-v$${ver}-$${target}"; \
	rm -rf dist && mkdir -p "dist/$${name}"; \
	cp "$(BIN)" "dist/$${name}/"; \
	for f in LICENSE README.md; do [ -f "$$f" ] && cp "$$f" "dist/$${name}/"; done; \
	tar -C dist -czf "dist/$${name}.tar.gz" "$${name}"; \
	rm -rf "dist/$${name}"; \
	(cd dist && LC_ALL=C sha256sum cinch-* > SHA256SUMS)

clean:
	$(MISE) cargo clean
	rm -rf dist .ruff_cache tests/__pycache__ scripts/__pycache__

clean-intermediates:
	rm -rf target/debug target/release/deps target/release/incremental target/release/build \
		target/release/.fingerprint target/release/examples target/release/cinch.d \
		target/.rustc_info.json target/CACHEDIR.TAG .ruff_cache tests/__pycache__ scripts/__pycache__
