# DESIGN

cinch installs per-host trees of plain files from a control machine, in the
spirit of slack: stage, normalize, install with rsync. it adds what slack
lacks for the operations repo: layers instead of roles, permissions as data,
change-triggered hooks, push over ssh, an exact dry run and rollback.

see REQUIREMENTS.md for the numbered requirements (R1..R21) referenced here.

## overview

```
control machine (rust)                     host (sh + rsync)
----------------------                     -----------------
read cinch.toml
merge layers -> stage/                     $ROOT/var/lib/cinch/  (0700)
  files/   normalized modes                  stage/    <- last applied stage
  toolbox/ merged layer toolbox              preview/  <- incoming push / run
  depends/ merged layer depends              orig/     <- pre-cinch baselines
  manifest managed file paths                runs/<id>/changes
  diverted paths to divert                   runs/<id>/backup/
  hooks    concatenated
  owners   non-root ownership
  dirs     dirs a perms rule covers
  env      passed-through variables
  meta     host, root, keep_runs
  cinch-host (embedded)
rsync stage/ -> host  ------------------>  preview/cinch-host push|run
                                           stage/cinch-host push|rollback|runs
                                             chown from owners
                                             rsync -n -i + cleanup/divert plan
                                             record orig, backup, apply, hooks
```

the control machine never needs root. the host never sees the repo, other
hosts' trees, or perl.

## repo layout

cinch reads the existing operations layout as is:

```
cinch.toml
common/
  overlay/        tree installed at $ROOT
  toolbox/        optional, put on PATH for hooks
  depends/        optional, merged into $STAGE/depends for tools
  perms           optional
  hooks           optional
  diverted        optional, newline-separated relative paths to remove on host
  blobs           optional, `<source> <dest>` mappings for out-of-repo binaries/tarballs
hosts/<host>/
  overlay/ toolbox/ depends/ perms hooks diverted blobs
```

other files in a layer (Makefile, README.md) are ignored by cinch.

### cinch.toml

TOML config parsed with `toml` + `serde` (R18). unknown keys are rejected.

```toml
# default target hosts when --hosts / -H is omitted
hosts = ["web", "db"]

# default tasks when cinch is invoked with no subcommand, executed in order
# per host; each entry is a command string or argv array (also supports [host.<name>].tasks)
tasks = ["push", "run update"]

# layers merged in order for each host, later wins. {host} is the host name.
# missing layer directories are skipped
layers = ["common", "hosts/{host}"]

# variables passed from the control machine's environment to hooks
env = ["LANG"]

# state directory on the host, relative to the root (also supports [host.<name>].state)
state = "var/lib/cinch"

# install root on the host (also supports [host.<name>].root, e.g. for termux)
root = "/"

# number of runs to retain per host after install (0 disables pruning)
keep_runs = 10

# optional gitignore-style patterns skipped when staging overlay/, toolbox/, depends/
# (also supports [host.<name>].ignore)
ignore = ["*.swp", "*~"]

# follow .gitignore files from the repo root into each layer tree (default false;
# also supports [host.<name>].gitignore)
gitignore = true

# optional interactive command for `cinch shell` (string or argv; empty means login shell;
# also supports [host.<name>].shell)
shell = ["screen", "-x", "-R", "-S", "control"]

# per-host overrides live under [host.<name>]
[host.router]
layers = ["common", "groups/openwrt", "hosts/{host}"]
tasks = ["push"]
shell = []

[host.phone]
root = "/data/data/com.termux/files/usr"
```

## stage

built under `$XDG_CACHE_HOME/cinch/<host>/stage`, top directory 0700 (R5),
and removed immediately after sending to the host so secrets do not linger
in the local cache.

1. for each layer in order, copy `overlay/` into `stage/files/`, `toolbox/`
   into `stage/toolbox/`, and `depends/` into `stage/depends/`, skipping paths
   matched by `.gitignore` (when `gitignore = true`) or `ignore` rules (last
   matching rule wins, with `!` negation and trailing `/` for directories).
   read optional `diverted`. a later
   layer wins per path (R2, R21): a later `overlay/` entry replaces an earlier
   `overlay/` entry or un-diverts an earlier `diverted` entry, and a later
   `diverted` entry removes an earlier layer's `overlay/` entry. a path that is
   a file in one layer and a directory in another, or appears in both `overlay/`
   and `diverted` in the same layer, is an error.
2. normalize every mode (R3): files 0644, executable files 0755, dirs 0755.
   symlinks are kept as symlinks.
3. apply `perms` rules (below), which can change modes and record owners.
4. concatenate every layer's `hooks` in layer order into `stage/hooks`.
5. write `manifest`, `diverted`, `hooks`, `owners`, `blob_owners`, `dirs`,
   `env`, `meta` (`HOST`, `ROOT`, `KEEP_RUNS`) and the embedded `cinch-host`.

### blobs

a per-layer `blobs` file lists `<source> <dest>` mappings (one per line, `#`
comments ignored) for large or locally built artifacts kept outside git (R22):

```
~/src/project/target/release/tool   usr/local/bin/tool
../app/dist/prod.tar.gz             srv/app/images/
```

- `<source>` expands `~/` via `$HOME`, resolves relative paths against the repo
  root, and follows symlinks to the real target file.
- `<dest>` is a relative host path. a trailing `/` appends the resolved source
  filename (so a `prod.tar.gz` symlink installs under its versioned target
  name). later layers win per resolved `<dest>`; conflicts with `overlay/` or
  `diverted` fail staging.
- modes and owners follow `R3`/`R4`/`perms` (stored in `stage/blob_owners`).
- `send_stage` creates `$STATE/blob-ref/blobs -> $ROOT` in the existing
  `--rsync-path` prep step and passes `--compare-dest=$STATE/blob-ref` to the
  single stage `rsync` call, so unchanged blobs transfer zero bytes and never
  land in `preview/blobs/`.
- `cinch-host` moves staged blobs atomically into `$ROOT` (hardlink + `rename`
  on the same filesystem, `rsync --remove-source-files` across filesystems),
  removes `$STAGE/blobs`, excludes `/blobs` from `promote_stage`, skips `orig/`
  and `runs/<id>/backup/` snapshots for blobs, and feeds `blob <dest>` entries
  into `hooks` (`CHANGED`).
- `cinch run` (without `push`) and `--no-blobs` / `CINCH_NO_BLOBS=1` skip
  `blobs` so machines without local build outputs can still push configs.

`cinch stage <host> <dir>` writes the stage to a directory for inspection.
it refuses to overwrite an existing non-empty directory unless it carries a
`.cinch-stage` marker from a previous stage.

### perms

one rule per line, `path owner group mode`, with `-` keeping the default:

```
root            root root 0600
etc/wireguard   root root 0600
home/*/.ssh     -    -    0600
srv/www         www-data www-data -
```

- a rule covers the path it names and everything below it. this keeps
  toolbox/private-paths' recursive meaning.
- `*` and `?` match within one path component.
- rules from all layers are read in layer order. each matching rule updates
  the non-`-` fields it specifies (field-wise inheritance, last match wins),
  so general rules go first and more specific rules can tighten mode without
  repeating owner/group.
- one mode serves files and directories: execute follows read for dirs and
  executable files. `0600` gives files 0600, scripts 0700 and dirs 0700, and
  the default `0644` gives 0644, 0755 and 0755.
- under `home/<user>/` the default owner is `<user>` and the default group is
  their login group, as push-overlay does today (R4). on a host without that
  user, cinch warns and leaves root as owner.
- owner and group are names resolved on the host, never uids, so the control
  machine's uid 1000 cannot leak.

modes are applied on the control machine and survive the send. ownership
needs root, so it goes into `stage/owners` (`owner group path`, only paths
that are not root:root) and the installer applies it to the host's private
copy of the stage before installing. every file reaches $ROOT with its final
owner and mode in one rsync rename, as in slack (R5).

`stage/dirs` lists every staged directory a rule covers. those are enforced
even if they already exist, for example `/root` 0700 and `/etc/wireguard`
0700. directories no rule covers follow slack: created with stage modes if
missing, otherwise left alone (R7). this is the answer to the slack author's
fixfiles-and-dirs note: a directory is described only when a rule names it.

## send

local or remote is decided per host (R8, R10):

- remote: `$CINCH_SSH <host> ...` (default `ssh`), and rsync with
  `-e "$CINCH_SSH"`. remote hosts connect directly as root (or the app user
  on termux), configured via `~/.ssh/config`.
- local (host equals `hostname -s`): commands run directly, through `sudo`
  unless cinch is already root.

`CINCH_SSH` is how the e2e tests run the remote path inside a user namespace
(R17).

the stage is sent with
`rsync -rlp --checksum --delete stage/ <host>:$ROOT/$STATE/preview/`. rsync
runs as root on the host and without `--owner`, so everything arrives
root:root. the state directory is created 0700 first, through
`--rsync-path="mkdir -p -m 0700 ... && rsync"`. all pushes and `cinch run` send
to `preview/` so the previously applied stage in `stage/` stays intact for
diffing disappeared managed paths and offline recovery; `cinch-host push`
promotes `preview/` to `stage/` only after planning changes (and confirming in
interactive mode). when running interactively over default `ssh` from a
terminal, cinch passes `-t` so prompts in tools like `apt-get` get a pty.

## host runner (`cinch-host`)

`$ROOT/$STATE/stage/cinch-host [-n] [-y] [-v|-q] [-f] [--root dir] push|rollback [run]|runs|run <tool> [args...]`

POSIX sh, rsync, find, diff, chown, id, date, mkdir, rm. no bashisms (R9).
`cinch-host` reads `HOST`, `ROOT`, and `KEEP_RUNS` from `meta` in its own
stage directory, so it can also be invoked directly on the host with zero
extra arguments and no control machine or network access (re-applying the
cached stage, rolling back, listing runs, or running merged tools offline).

1. apply `owners` to `stage/files` (`chown -h`). an owner unknown on the host
   gets a warning and stays root.
2. build the file list as slack-installfiles does: every non-directory, every
   directory missing from $ROOT, and every path in `dirs`.
3. compare: `rsync -n -i --relative --no-implied-dirs --checksum --perms
   --owner --group --links --devices --files-from=list stage/files/ $ROOT/`.
   `--checksum` without `--times` means a new checkout's mtimes never count
   as a change (R6). in addition, plan cleanup and diversions before promoting
   `preview/` to `stage/`:
   - paths in `diverted` that exist on `$ROOT` are planned for diversion
     (directories are refused).
   - paths previously tracked (union of previous `stage/manifest`, previous
     `stage/diverted`, `orig/files/`, and `orig/created`) that are absent from
     both the new `manifest` and new `diverted` are planned for restoration
     from `orig/files/` if a pre-cinch original was saved, or removal if cinch
     created them (R20, R21).
4. preview: print itemized lines, `would divert`/`would remove`/`would restore`
   lines, `diff -u` for changed regular files, and run matching hooks with
   CINCH_DRYRUN=1 (R15, R16). stop.
5. install: acquire an atomic lock directory `$ROOT/$STATE/lock`. unless `-y`
   or `CINCH_BATCH=1` is set, show the preview (diffs and dry-run hooks) and
   prompt `[Y/n]` before mutating, aborting non-zero if declined (no prompt if
   there are no changes). once confirmed, promote `preview/` to `stage/` if
   needed, record pre-cinch host baselines into `$ROOT/$STATE/orig/` on first
   touch (`orig/files/` for pre-existing files/symlinks, `orig/created` and
   `orig/created_dirs` for newly created paths), copy all affected existing
   paths into `runs/<id>/backup/` with
   `rsync -dlptgoD --checksum --relative --no-implied-dirs`, snapshot `hooks`,
   `env`, `toolbox/`, and orig undo metadata into `runs/<id>/`, and save all
   actions in `runs/<id>/changes` (R11). then run rsync without `-n`, apply
   diversions, removals, restores from `orig/files/`, and empty-dir pruning for
   `orig/created_dirs`, prune older runs beyond `keep_runs`, and run hooks with
   `CINCH_DRYRUN=0` and `CINCH_BATCH=1`. a failing hook leaves applied changes
   in place so the operator can inspect or run `rollback`.

`<id>` is `date -u +%Y%m%dT%H%M%SZ`.

### baseline tracking and `diverted`

`$ROOT/$STATE/orig/` (0700) records the pre-cinch host state the first time
cinch touches a path, and is never overwritten by subsequent pushes while that
path stays managed or diverted:

- if a path existed on `$ROOT` (file or symlink), its original copy (mode,
  owner, group, symlink target) is saved to `orig/files/<rel>`.
- if a path did not exist on `$ROOT`, it is listed in `orig/created` (and newly
  created directories in `orig/created_dirs`).
- when a path disappears from both `overlay/` and `diverted`, cinch restores
  `orig/files/<rel>` back to `$ROOT` if present (putting the pre-cinch file
  back), or deletes the cinch-created file and prunes empty directories listed
  in `orig/created_dirs`.
- rolling back a run restores both `$ROOT` and `$ROOT/$STATE/orig/` to their
  pre-run state.

## hooks

`hooks` lines are `pattern command...`:

```
etc/nftables.conf               push-nftables
etc/wireguard/*                 push-wireguard
etc/systemd/system/*            systemctl daemon-reload
```

- patterns are sh `case` patterns, so `*` also matches `/`.
- a hook runs once if any changed path matches, in hooks-file order, which is
  layer order. identical lines from two layers run once.
- the environment is cleared (R13) and set to:
  - `CINCH_DRYRUN` 0 or 1
  - `CINCH_BATCH` 0 or 1 (always 1 when applying hooks after push/rollback confirmation)
  - `CINCH_VERBOSE` 0 or 1
  - `CINCH_QUIET` 0 or 1
  - `CINCH_FORCE` 0 or 1
  - `ROOT` the install root
  - `HOST` the host name
  - `CHANGED` the matching paths, one per line
  - `STAGE` the host's stage directory
  - `PATH` `stage/toolbox` followed by the host's PATH
  - the `env` allowlist, values taken on the control machine
- hooks run in the host's stage directory. a failing hook stops the run,
  which exits non-zero. later hooks are listed as skipped.
- in a dry run the hook runs with CINCH_DRYRUN=1 and must change nothing. the
  repo convention (CINCH_DRYRUN=1 shows and changes nothing) becomes part of
  the hook contract.

output, all lowercase:

```
cinch: web: >f.st...... etc/nftables.conf
cinch: web: would run push-nftables (etc/nftables.conf)
```

## rollback

`cinch [-n] [-y] rollback <host> [run]`, defaulting to the latest run that has
not already been rolled back (single-run undo):

1. unless `-y` or `CINCH_BATCH=1` is set, preview the restores, removals, and
   dry-run hooks and prompt `[Y/n]` before mutating.
2. restore the run's backed-up paths from `backup/` over $ROOT with
   `--checksum` without altering untouched parent directories.
3. remove the paths the run created (itemized `+++++++++`), files first, then
   empty directories deepest first.
4. write a `rolled_back` marker in `runs/<id>/` so repeating `rollback` does
   not re-apply the same run (`cinch runs` marks rolled-back runs).
5. run the hooks snapshotted with the run (`runs/<id>/hooks` and `toolbox/`)
   for the run's changed paths.

with `-n` or `CINCH_DRYRUN=1`, rollback previews restores, removals, and hook
dry runs without prompting, modifying `$ROOT`, or writing `rolled_back`.

`cinch runs <host>` lists the run ids with their changed path counts.

## workflows (`run`)

`cinch run` executes an executable tool from the host's merged `toolbox/`
directory (for example `health`, `update`, `provision`, or an existing hook
tool like `push-nftables`), replacing `/srv/toolbox` and `/srv/host` for
control-machine-initiated workflows:

1. build and send the host's stage to `$ROOT/$STATE/preview/` (leaving both
   `$ROOT` and the last pushed `$ROOT/$STATE/stage/` untouched).
2. invoke `preview/cinch-host [--root <root>] [-n] [-y] [-v|-q] [-f] run <tool> [args...]`,
   which runs `$STAGE/toolbox/<tool>` in `$STAGE` with the same cleared
   environment as hooks (`CINCH_DRYRUN`, `CINCH_BATCH`, `CINCH_VERBOSE`, `CINCH_QUIET`, `CINCH_FORCE`, `ROOT`, `HOST`,
   `STAGE`, `PATH` with `$STAGE/toolbox` first, allowlisted `env`, and empty
   `CHANGED`).

scripts that must run locally on the host without the control machine (for
example from a systemd timer) belong in `overlay/usr/local/sbin/`.

## cli

```
cinch [-C repo] [-n] [-y] [-H hosts] [--root dir]
cinch [-C repo] [-n] [-y] [-H hosts] [--root dir] push
cinch [-C repo] [-n] [-y] [-H hosts] [--root dir] run <tool> [args...]
cinch [-C repo] [--root dir] stage <host> <dir>
cinch [-C repo] [-n] [-y] [-H hosts] [--root dir] rollback [run]
cinch [-C repo] [-H hosts] [--root dir] runs
cinch [-C repo] [-H hosts] hosts
cinch [-C repo] [-n] [-H host] shell [host] [-- cmd...]
```

invoking `cinch` without a subcommand executes the operations configured in
`tasks` (or `[host.<name>].tasks`) per target host, supporting `push`,
`run <tool> [args...]`, `rollback [run]`, and `runs` (each as a command string
or argv array). multiple operations for the same host stage and sync once (only
when the list contains a `push` or `run`) and chain all host commands with `&&`
in a single ssh/sudo session (or run each step and exit with the last failure
when `-k` / `--keep-going` or `CINCH_KEEP_GOING=1` is set, also continuing to
remaining target hosts before exiting non-zero). `-H` / `--hosts` limits execution to a comma-separated (or
repeated) subset of hosts; omitting it targets the `hosts = [...]` list in
`cinch.toml` (error if neither is set). `-n` and `CINCH_DRYRUN=1` are the same
thing. `-y` and `CINCH_BATCH=1` are the same thing. `-v` / `--verbose` and
`CINCH_VERBOSE=1` stream `rsync -v --progress` directly (both during stage sync
and host-side installs, promotions, backups, and rollbacks), log merged layers
while staging, and pass `CINCH_VERBOSE=1` to hooks and tools. `-q` / `--quiet` and `CINCH_QUIET=1`
(mutually exclusive with `-v` / `--verbose`, requiring `-y` or `-n` for
mutating/tool operations and disallowed on `shell`) show only cinch's own step
lines, buffer child stdout/stderr privately under `$STATE`, discard it on
success, dump the failed step's captured output on non-zero exit, and pass
`CINCH_QUIET=1` to hooks and tools. `-f` / `--force`
and `CINCH_FORCE=1` pass `CINCH_FORCE=1` to hooks and tools to override safety
or drain gates. `--root` overrides
`root`/`[host.<name>].root` (default `/`), and sets both the install root and
the state directory, so one flag gives a scratch host.

## implementation

- rust 2021 with minimal dependencies (std, clap for CLI parsing, and serde plus
  toml for config parsing): a component glob matcher and a recursive copy are
  small enough to own (R18).
- cinch-host is embedded with `include_str!` and written to every stage, so
  the host never needs cinch installed and always runs the matching version.
- toolchain pinned with mise (rust, python).

## testing

python unittest e2e tests (`make test-e2e`) run the built binary inside
`unshare --map-auto --map-root-user`, against a scratch root, with
`CINCH_SSH` pointing at a stub that drops the host and runs the command
locally. this covers real chown, the remote and the local transport, and the
sh installer under `dash` (and busybox `sh` when present).

the operations bugs become the first red tests:

- a 664/775 checkout installs 644/755, and an existing / /etc /usr /root keep
  their modes
- a file owned by uid 1000 on the control machine installs root:root
- home/<user>/ paths belong to the user, the rest of their home is untouched
- a 600 file in the checkout installs 644 unless a rule says otherwise
- a path in common and in the host installs the host's copy, and a second
  push reports nothing
- a changed etc/nftables.conf runs its hook once with CHANGED set, and an
  unchanged one does not
- a dry run lists changes and runs hooks with DRYRUN=1, and $ROOT is
  byte-for-byte unchanged
- rollback restores the old content, owner and mode and removes created
  files
- a host's stage holds nothing from other hosts' layers

## open questions

- should hooks also run before install (a preinstall), for stopping a
  service before its files change? the design leaves them out until a host
  needs them.
- secrets and templates (out of scope) would decide whether the stage ever
  holds data that is not in the repo.
