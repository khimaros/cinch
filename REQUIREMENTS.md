# REQUIREMENTS

draft, derived from the operations repo (DESIGN.md requirements, the bugs
fixed in scripts/sync and toolbox/push-*) and the slack 0.15.2 review. the
letters in brackets refer to the operations requirement codes.

## config

- R1. config is trees of plain files, one per layer. the common case needs no
  metadata. [O]
- R2. layers are ordered directories (common, then groups, then the host)
  merged into one stage in one pass. a later layer wins per path. the
  operations layout (common/, hosts/<host>/) works without a reshuffle. [R]
- R3. ownership and modes never come from the checkout. files default to
  root:root 0644 (0755 if executable), dirs to 0755, whatever the umask or the
  sender's uid.
- R4. ownership and modes that differ from the default are data, in a
  per-layer `perms` file, covering files and directories. paths under
  home/<user>/ default to that user.
- R5. private files land atomically with their final modes and are never
  readable by others in the stage, on the control machine or on the host.

## install

- R6. idempotent: a second run with an unchanged config reports and changes
  nothing. [M]
- R7. existing directories keep their owners and modes unless a `perms` rule
  covers them. missing directories are created with stage modes.
- R8. push from a control machine. each host receives only its own merged
  stage, never another host's tree or the repo. [C]
- R9. the host side needs POSIX sh and rsync only, so termux and openwrt
  qualify.
- R10. the host running cinch is installed locally through sudo, without ssh.
- R11. every changed, removed, restored, or diverted file is backed up before
  it is modified, and a run can be rolled back.
- R20. when a previously managed file leaves the config (renamed or deleted),
  cinch restores its pre-cinch host original if one existed when cinch first
  touched the path, or removes the file (and empty directories cinch created).
- R21. a per-layer `diverted` file lists relative host paths to remove even if
  cinch never managed them; originals are preserved in `$STATE/orig/` so
  removing a path from `diverted` restores it. later layers override earlier
  layers between `overlay/` and `diverted`.
- R22. a per-layer `blobs` file maps out-of-repo local files or symlinks to
  host destinations (`<source> <dest>`), synced in the same rsync pass via
  `--compare-dest` (zero bytes transferred when unchanged), moved atomically
  into `$ROOT` without lingering in `$STATE` or rollback backups, governed by
  `perms`, and firing matching `hooks`. `--no-blobs` / `CINCH_NO_BLOBS=1` and
  `cinch run` skip blobs so config pushes stay portable.

## hooks

- R12. hooks run only when a path they watch changed, with the changed paths
  in CHANGED. [N] [S] [X]
- R13. hooks get CINCH_DRYRUN, CINCH_BATCH, ROOT, HOST, CHANGED and an
  allowlist of variables passed through from the control machine, and nothing
  else from the caller's environment.
- R14. hooks never touch rules owned by other tools (the `nft flush ruleset`
  lesson): cinch itself only installs files, so this is a hook author rule,
  and the docs say so.

## preview and confirmation

- R15. CINCH_DRYRUN=1 (or -n) shows every file change, with content diffs, and
  every hook that would run and why, and changes nothing outside cinch's own
  state directory on the host. [P] [Y]
- R16. a dry run RUNS the hooks with CINCH_DRYRUN=1 so they can report what
  they would do. no interactive prompt.
- R19. mutating commands (`push`, `rollback`, and `run` tools) prompt before
  mutating by default (`CINCH_BATCH=0`); `-y`/`--yes` or `CINCH_BATCH=1`
  enables non-interactive batch mode.

## testing and implementation

- R17. everything above runs against a scratch root (--root), with ssh
  replaceable, so it is covered by e2e tests in a user namespace with real
  chown. [I]
- R18. minimal dependencies: a rust control binary (std, clap for CLI parsing,
  and serde plus toml for config parsing) and an embedded sh installer.

## out of scope for now

- templates fed from a per-host secrets dir outside the repo [T]
- per-layer `packages` lists through apt/opkg/pkg hooks [A]
- facts and host variables [F] [V]
