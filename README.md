# cinch

push layered plain-file configs from a control machine to Linux, macOS, OpenWrt, and Termux hosts over SSH or sudo.

```text
common/ + hosts/<host>/   --stage & rsync-->   host (POSIX sh + rsync)
  overlay/ perms hooks                           preview diffs -> backup -> apply
  toolbox/ diverted blobs                        change-triggered hooks + rollback
```

status: active | tags: cli, linux

cinch picks up the slack in configuration management as a spiritual successor to [slack](https://www.sundell.net/~alan/projects/slack/). keep plain files in git, merge ordered layers on the control machine, and install atomically with diffs, hooks, and rollback while target hosts only need POSIX `sh` and `rsync`.

## features

- **ordered layers and declarative permissions**: merge `common/` -> group layers -> `hosts/<host>/` (later wins), normalize checkout modes, and set owners/modes via `perms` rules so local uids and umasks never leak.
- **exact preview and confirmation**: `-n` (`CINCH_DRYRUN=1`) shows itemized rsync changes, unified diffs, and hook dry runs without modifying `$ROOT`; mutating commands prompt `[Y/n]` unless `-y` (`CINCH_BATCH=1`) is passed.
- **backups, rollback, and baseline cleanup**: every run snapshots changed files and hooks under `$ROOT/$STATE/runs/<id>/` for single-run undo (`cinch rollback`), while `orig/` restores pre-cinch originals when files leave `overlay/` or `diverted`.
- **change-triggered hooks and toolbox workflows**: run `hooks` in a cleared environment only when watched paths change, execute ad-hoc scripts via `cinch run <tool>`, and sync out-of-repo binaries via `blobs`.
- **chained tasks and offline recovery**: bare `cinch` runs per-host `tasks` over a single SSH/sudo session; every confirmed push caches `$ROOT/$STATE/stage/cinch-host` for offline push, rollback, or tool runs on the host.

## quick start

install a prebuilt release binary with [reap](https://github.com/khimaros/reap) (or download a tarball and verify `SHA256SUMS` from [GitHub Releases](https://github.com/khimaros/cinch/releases)):

```sh
reap install github.com/khimaros/cinch
cinch --version
```

in a config repo with `cinch.toml` and `common/overlay/`:

```sh
cinch -n push    # preview file diffs and hook dry runs
cinch -y push    # apply changes non-interactively
```

## usage

common day-to-day commands:

```sh
cinch                         # run per-host `tasks` from cinch.toml
cinch -n push                 # preview changes and hook dry runs
cinch -H web,db push          # push only selected hosts (prompts [Y/n])
cinch run health              # run merged toolbox/health in preview stage
cinch rollback                # undo the latest push on target hosts
cinch runs                    # list recorded runs per host
cinch stage web /tmp/stage    # inspect a host's merged stage locally
cinch hosts                   # print resolved target hosts
cinch shell web               # open configured shell on a host
```

useful flags: `-C <repo>` (config repo, default `.`), `-H/--hosts`, `-n` (`CINCH_DRYRUN=1`), `-y` (`CINCH_BATCH=1`), `-k/--keep-going`, `-v/--verbose`, `-q/--quiet` (`CINCH_QUIET=1`, mutually exclusive with `-v`; suppresses child output on success and dumps it on failure), `-f/--force`, `--no-blobs`, and `--root <dir>`.

minimal `cinch.toml` and repo layout:

```toml
hosts = ["web", "db"]
tasks = ["push", "run update"]
layers = ["common", "hosts/{host}"]
env = ["LANG"]

[host.router]
layers = ["common", "groups/openwrt", "hosts/{host}"]
tasks = ["push"]

[host.phone]
root = "/data/data/com.termux/files/usr"
```

```text
cinch.toml
common/          overlay/ toolbox/ depends/ perms hooks diverted blobs
hosts/<host>/    overlay/ toolbox/ depends/ perms hooks diverted blobs
```

## architecture

```text
control machine (Rust)                 target host (POSIX sh + rsync)
  cinch.toml + layers                    $ROOT/var/lib/cinch/ (0700)
  -> stage/ (normalized modes) --rsync->   preview/ -> promote -> stage/
  -> embed cinch-host                      orig/    (pre-cinch baselines)
                                           runs/<id>/{backup,changes,hooks}
```

the Rust control binary never needs root: it merges layers into a private local cache directory, applies mode normalization and `perms`, embeds the POSIX `sh` runner (`cinch-host`), rsyncs to `$ROOT/$STATE/preview/`, removes the local cache stage, and invokes `cinch-host` over SSH (or local `sudo` when the host matches the local hostname). each host receives only its own merged tree.

caveats: target hosts require POSIX `sh` and `rsync`; cinch intentionally omits a built-in template engine or secret store; host-local scheduled jobs (such as systemd timers) belong in `overlay/usr/local/sbin/` rather than `toolbox/`. see [DESIGN.md](DESIGN.md) for the full CLI, `cinch.toml`, `cinch-host` offline usage, `diverted`, `blobs`, and hook environment specification.

## development

toolchains are pinned in [mise.toml](mise.toml):

```sh
mise install
make                      # build target/release/cinch
make lint                 # cargo fmt, clippy, shellcheck, ruff, ASCII check
make test                 # cargo tests and release workflow tests
make test-e2e             # Python e2e suite in a user namespace with real chown
make precommit            # full pre-commit gate (lint, build, test)
make release              # package dist/cinch-vX.Y.Z-<target>.tar.gz + SHA256SUMS
make bump                 # file-only version bump (LEVEL=minor|patch|major, VERSION=)
make clean-intermediates  # remove debug/intermediate artifacts, keeping release binary
```

see [REQUIREMENTS.md](REQUIREMENTS.md) and [DESIGN.md](DESIGN.md) for requirements and detailed architecture.
