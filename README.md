# cinch

picks up the slack in configuration management

cinch installs per-host trees of plain files from a control machine over ssh
(or locally through sudo). it merges ordered config layers, normalizes modes,
applies declarative permission rules, backs up changed files for rollback, and
runs change-triggered hooks.

cinch is a spiritual successor of https://www.sundell.net/~alan/projects/slack/

## requirements

- control machine: rust 2021 (std, clap, serde, toml), rsync, ssh
- target host: POSIX sh (dash, busybox sh, etc.) and rsync

## build and test

```sh
make            # build target/debug/cinch
make test-e2e   # run python e2e suite in a user namespace with real chown
make precommit  # run clippy, shellcheck, python syntax check, and ASCII check
```

## usage

```sh
cinch [-C repo] [-n] [-y] [-H hosts] [--root dir]
cinch [-C repo] [-n] [-y] [-H hosts] [--root dir] push
cinch [-C repo] [-n] [-y] [-H hosts] [--root dir] run <tool> [args...]
cinch [-C repo] [--root dir] stage <host> <dir>
cinch [-C repo] [-n] [-y] [-H hosts] [--root dir] rollback [run]
cinch [-C repo] [-H hosts] [--root dir] runs
cinch [-C repo] [-H hosts] hosts
cinch [-C repo] [-n] [-H host] shell [host] [-- cmd...]
```

when invoked without a subcommand, `cinch` runs the operations configured by
`default` (or `[host.<name>].default`) in `cinch.toml`, per target host
(staging and syncing at most once per host and chaining all host commands in a
single ssh/sudo session).

- `-C repo`: config repository containing `cinch.toml` (default `.`)
- `-H`, `--hosts host1,host2`: target a subset of hosts (comma-separated or repeatable; defaults to `hosts = [...]` in `cinch.toml`)
- `-n` or `CINCH_DRYRUN=1`: preview itemized changes, unified diffs, and hook dry runs
- `-y` or `CINCH_BATCH=1`: assume yes for prompts and run in non-interactive batch mode (default prompts before mutating)
- `-k`, `--keep-going` or `CINCH_KEEP_GOING=1`: continue running remaining operations and hosts after a failure, exiting non-zero if any host failed
- `-v`, `--verbose` or `CINCH_VERBOSE=1`: stream `rsync -v --progress` output directly, log merged layers, and pass `CINCH_VERBOSE=1` to hooks and tools
- `-f`, `--force` or `CINCH_FORCE=1`: pass `CINCH_FORCE=1` to hooks and tools to override safety or drain gates
- `--no-blobs` or `CINCH_NO_BLOBS=1`: skip per-layer `blobs` manifests (also skipped automatically by `cinch run`)
- `--root dir`: override target root and state prefix (default from `cinch.toml` or `/`)
- `CINCH_SSH`: ssh command override for remote hosts (default `ssh`)

## offline host usage (`cinch-host`)

every confirmed push caches that host's merged stage and embedded POSIX `sh`
runner at `$ROOT/$STATE/stage/cinch-host` (dry-run pushes, unconfirmed pushes,
and `cinch run` use `$ROOT/$STATE/preview/` so they never clobber the cached
stage). directly on the host, with no network or control machine:

```sh
/var/lib/cinch/stage/cinch-host [-n] [-y] [-v] push
/var/lib/cinch/stage/cinch-host [-n] [-y] [-v] rollback [run]
/var/lib/cinch/stage/cinch-host runs
/var/lib/cinch/stage/cinch-host [-n] [-y] [-v] run <tool> [args...]
```

## cinch.toml

```toml
hosts = ["web", "db"]
default = ["push", "run update"]
layers = ["common", "hosts/{host}"]
env = ["LANG"]
root = "/"
state = "var/lib/cinch"
keep_runs = 10
gitignore = true
ignore = ["*.swp", "*~"]
shell = ["screen", "-x", "-R", "-S", "control"]

[host.router]
layers = ["common", "groups/openwrt", "hosts/{host}"]
default = ["push"]
shell = []

[host.phone]
root = "/data/data/com.termux/files/usr"
```

`default` (and `[host.<name>].default`) accepts operations (`push`,
`run <tool> [args...]`, `rollback [run]`, `runs`) as command strings or argv
arrays (for example `["run", "update", "--msg", "two words"]`), executed in
order for each target host. `[host.<name>].state`, `[host.<name>].ignore`,
`[host.<name>].gitignore`, and `[host.<name>].shell` are also supported per
host. `shell` sets the interactive command run by `cinch shell` (string or argv;
empty means a plain login shell via `sudo -i` locally or `ssh -t` remotely,
defaulting to the local host when omitted). `cinch hosts` prints resolved target
hosts one per line. `ignore` accepts
gitignore-style glob patterns (`*`, `?`, `[...]`, `**`, trailing `/` for
directories, leading `!` for negation) anchored to each layer's `overlay/`,
`toolbox/`, and `depends/` roots; `gitignore = true` also follows `.gitignore`
files from the repo root down into each layer tree.
set `keep_runs = 0` to disable run pruning.

## repo layout

```text
cinch.toml
common/
  overlay/    tree installed at $ROOT
  toolbox/    optional, prepended to PATH for hooks and runnable via `cinch run`
  depends/    optional, merged into $STAGE/depends for tools like `provision`
  perms       optional, `path owner group mode` rules (`-` keeps default)
  hooks       optional, `pattern command...` lines (sh `case` patterns)
  diverted    optional, relative host paths to remove (restored if later un-diverted)
  blobs       optional, `<source> <dest>` local binaries/tarballs synced outside git
hosts/<host>/
  overlay/ toolbox/ depends/ perms hooks diverted blobs
```

### managed file cleanup and `diverted`

on first touch of a path, cinch records its pre-cinch state under
`$ROOT/$STATE/orig/` (saving any pre-existing file or symlink into
`orig/files/`, or marking cinch-created paths in `orig/created`).

- when a managed file is renamed or removed from `overlay/`, the next push
  restores its pre-cinch original from `orig/files/` if one existed, or removes
  the cinch-created file and prunes empty directories cinch created.
- a per-layer `diverted` file lists relative paths (one per line, `#` comments
  ignored) to remove from `$ROOT` even if cinch never managed them; later layers
  override earlier layers between `overlay/` and `diverted`. removing a path
  from `diverted` restores the saved original from `orig/files/`.
- all removals, diversions, and restores preview with diffs (skipping private
  files), trigger matching hooks, and undo cleanly via `cinch rollback`.

### hooks contract

hooks run in the host's stage directory with a cleared environment containing
`CINCH_DRYRUN`, `CINCH_BATCH`, `CINCH_VERBOSE`, `CINCH_FORCE`, `ROOT`, `HOST`, `CHANGED`, `STAGE`, `PATH`, and
variables allowlisted by `env` in `cinch.toml`. hooks must leave the host
unchanged when `CINCH_DRYRUN=1` and must not overwrite state owned by other
tools (for example, avoid flushing unrelated firewall tables).

see [DESIGN.md](DESIGN.md) and [REQUIREMENTS.md](REQUIREMENTS.md) for the full
specification.
