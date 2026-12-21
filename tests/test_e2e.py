"""end-to-end tests for cinch running in a user namespace with real chown."""

import grp
import os
import pty
import pwd
import shutil
import signal
import socket
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

BIN_PATH = Path(os.environ.get("CINCH_BIN", "target/debug/cinch")).resolve()
STATE_REL = "var/lib/cinch"
SSH_STUB_BODY = "#!/bin/sh\nshift\nexec sh -c \"$*\"\n"
DEFAULT_CONF = (
    'hosts = ["alpha"]\n'
    'layers = ["common", "hosts/{host}"]\n'
    'env = ["TEST_PASS"]\n'
    'state = "var/lib/cinch"\n'
)


def pick_non_root_user():
    """pick a real non-root user present in /etc/passwd with uid < 65534."""
    for name in ("www-data", "daemon", "mail", "sync", "bin", "sys"):
        try:
            entry = pwd.getpwnam(name)
            if 0 < entry.pw_uid < 65534 and 0 < entry.pw_gid < 65534:
                grp.getgrgid(entry.pw_gid)
                return entry
        except KeyError:
            continue
    for entry in pwd.getpwall():
        if 0 < entry.pw_uid < 65534 and 0 < entry.pw_gid < 65534:
            try:
                grp.getgrgid(entry.pw_gid)
                return entry
            except KeyError:
                continue
    raise RuntimeError("no suitable non-root user found in /etc/passwd")


def pick_second_user(exclude_uid):
    """pick a second real non-root user distinct from exclude_uid."""
    for name in ("daemon", "www-data", "mail", "sync", "bin", "sys"):
        try:
            entry = pwd.getpwnam(name)
            if 0 < entry.pw_uid < 65534 and 0 < entry.pw_gid < 65534 and entry.pw_uid != exclude_uid:
                grp.getgrgid(entry.pw_gid)
                return entry
        except KeyError:
            continue
    for entry in pwd.getpwall():
        if 0 < entry.pw_uid < 65534 and 0 < entry.pw_gid < 65534 and entry.pw_uid != exclude_uid:
            try:
                grp.getgrgid(entry.pw_gid)
                return entry
            except KeyError:
                continue
    raise RuntimeError("no second non-root user found in /etc/passwd")


def write_text(path, content, mode=0o644):
    """create parent directories, write ascii text, and apply exact mode."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    os.chmod(path, mode)


def file_mode(path):
    """return permission bits of path without following symlinks."""
    return stat.S_IMODE(os.lstat(path).st_mode)


def snapshot_tree(root, ignore_prefix=None):
    """capture relative paths, types, modes, owners, and contents under root."""
    snap = {}
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = Path(dirpath).relative_to(root)
        dirnames[:] = sorted(
            d for d in dirnames
            if not ignore_prefix
            or not str(rel_dir / d).lstrip("./").startswith(ignore_prefix)
        )
        for name in sorted(dirnames) + sorted(filenames):
            full = Path(dirpath) / name
            rel = str(full.relative_to(root))
            if ignore_prefix and rel.startswith(ignore_prefix):
                continue
            st = os.lstat(full)
            if stat.S_ISLNK(st.st_mode):
                body = ("link", os.readlink(full))
            elif stat.S_ISDIR(st.st_mode):
                body = ("dir", None)
            else:
                body = ("file", full.read_bytes())
            snap[rel] = (stat.S_IMODE(st.st_mode), st.st_uid, st.st_gid, body)
    return snap


class CinchE2ETest(unittest.TestCase):
    """end-to-end tests covering requirements R1 through R18."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cinch-e2e-"))
        self.repo = self.tmp / "repo"
        self.root = self.tmp / "root"
        self.cache = self.tmp / "cache"
        self.repo.mkdir()
        self.root.mkdir(mode=0o755)
        self.cache.mkdir()
        write_text(self.repo / "cinch.toml", DEFAULT_CONF)
        self.ssh_stub = self.tmp / "ssh-stub"
        write_text(self.ssh_stub, SSH_STUB_BODY, mode=0o755)
        self.user = pick_non_root_user()
        self.other = pick_second_user(self.user.pw_uid)

    def tearDown(self):
        for dirpath, _, _ in os.walk(self.tmp):
            try:
                os.chmod(dirpath, 0o700)
            except OSError:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cinch(self, args, extra_env=None, check=True, use_root=True, stdin_text=""):
        """invoke cinch against the test repo and optional scratch root."""
        env = os.environ.copy()
        env["XDG_CACHE_HOME"] = str(self.cache)
        env["CINCH_SSH"] = str(self.ssh_stub)
        env.pop("CINCH_DRYRUN", None)
        env.pop("CINCH_BATCH", None)
        env.pop("CINCH_VERBOSE", None)
        env.pop("CINCH_QUIET", None)
        env.pop("DRYRUN", None)
        if extra_env:
            env.update(extra_env)
        cmd = [str(BIN_PATH), "-C", str(self.repo)]
        if use_root:
            cmd.extend(["--root", str(self.root)])
        cmd.extend(args)
        proc = subprocess.run(
            cmd,
            env=env,
            input=stdin_text,
            text=True,
            capture_output=True,
            check=False,
        )
        if check and proc.returncode != 0:
            self.fail(
                f"cinch failed (rc={proc.returncode}):\n"
                f"cmd: {cmd}\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
            )
        return proc

    def test_checkout_modes_and_existing_dirs(self):
        """R3, R7: 664/775 checkout installs 644/755; existing dirs keep modes."""
        for rel, mode in (("etc", 0o750), ("usr", 0o751), ("root", 0o700)):
            d = self.root / rel
            d.mkdir(mode=mode)
            os.chmod(d, mode)
        os.chmod(self.root, 0o755)

        write_text(self.repo / "common/overlay/etc/app.conf", "a=1\n", 0o664)
        write_text(
            self.repo / "common/overlay/usr/local/bin/tool", "#!/bin/sh\n", 0o775
        )
        write_text(self.repo / "common/overlay/root/.profile", "x=1\n", 0o664)

        self.run_cinch(["-y", "push"])

        self.assertEqual(file_mode(self.root / "etc/app.conf"), 0o644)
        self.assertEqual(file_mode(self.root / "usr/local/bin/tool"), 0o755)
        self.assertEqual(file_mode(self.root / "root/.profile"), 0o644)
        self.assertEqual(file_mode(self.root), 0o755)
        self.assertEqual(file_mode(self.root / "etc"), 0o750)
        self.assertEqual(file_mode(self.root / "usr"), 0o751)
        self.assertEqual(file_mode(self.root / "root"), 0o700)
        self.assertEqual(file_mode(self.root / "usr/local"), 0o755)
        self.assertEqual(file_mode(self.root / "usr/local/bin"), 0o755)

    def test_checkout_owner_does_not_leak(self):
        """R3: checkout files owned by non-root install root:root."""
        src = self.repo / "common/overlay/etc/owned.conf"
        write_text(src, "owned\n", 0o644)
        os.chown(src, self.user.pw_uid, self.user.pw_gid)

        self.run_cinch(["-y", "push"])

        st = os.lstat(self.root / "etc/owned.conf")
        self.assertEqual((st.st_uid, st.st_gid), (0, 0))

    def test_home_user_ownership_and_untouched_home(self):
        """R4, R7: home/<user>/ belongs to user; rest of home is untouched."""
        uname = self.user.pw_name
        home_dir = self.root / "home" / uname
        home_dir.mkdir(parents=True)
        os.chmod(home_dir, 0o750)
        os.chown(home_dir, self.user.pw_uid, self.user.pw_gid)
        untouched = home_dir / "keep.txt"
        write_text(untouched, "untouched\n", 0o600)
        os.chown(untouched, self.user.pw_uid, self.user.pw_gid)

        write_text(
            self.repo / f"common/overlay/home/{uname}/.bashrc", "alias l=ls\n"
        )
        write_text(
            self.repo / "common/overlay/home/nosuchuser99/.bashrc", "hi\n"
        )

        proc = self.run_cinch(["-y", "push"])

        st = os.lstat(home_dir / ".bashrc")
        self.assertEqual((st.st_uid, st.st_gid), (self.user.pw_uid, self.user.pw_gid))
        self.assertEqual(file_mode(home_dir), 0o750)
        self.assertEqual(untouched.read_text(), "untouched\n")
        self.assertEqual(file_mode(untouched), 0o600)

        ghost = os.lstat(self.root / "home/nosuchuser99/.bashrc")
        self.assertEqual((ghost.st_uid, ghost.st_gid), (0, 0))
        self.assertIn("nosuchuser99", proc.stderr)

    def test_private_checkout_mode_and_perms_rules(self):
        """R3, R4, R5, R7: 0600 checkout normalizes to 0644; perms enforce rules."""
        uname = self.user.pw_name
        oname = self.other.pw_name
        ogrp = grp.getgrgid(self.other.pw_gid).gr_name

        # pre-create /root with loose mode to ensure perms rule tightens it
        (self.root / "root").mkdir(mode=0o755)
        os.chmod(self.root / "root", 0o755)

        write_text(self.repo / "common/overlay/etc/plain.conf", "pub\n", 0o600)
        write_text(self.repo / "common/overlay/root/secret", "sec\n", 0o644)
        write_text(self.repo / "common/overlay/etc/wireguard/wg0.conf", "k\n", 0o644)
        write_text(
            self.repo / "common/overlay/etc/wireguard/up.sh", "#!/bin/sh\n", 0o755
        )
        write_text(
            self.repo / f"common/overlay/home/{uname}/.ssh/id", "key\n", 0o644
        )
        write_text(
            self.repo / f"common/overlay/home/{uname}/sub/.ssh/f", "no\n", 0o644
        )
        write_text(self.repo / "common/overlay/srv/www/index.html", "hi\n", 0o644)
        write_text(
            self.repo / "common/perms",
            (
                "# perms rules\n"
                "root root root 0600\n"
                "etc/wireguard root root 0600\n"
                "home/*/.ssh - - 0600\n"
                f"srv/www {oname} {ogrp} -\n"
            ),
        )
        # host layer overrides a specific path under wireguard
        write_text(
            self.repo / "hosts/alpha/overlay/etc/wireguard/pub.txt", "p\n", 0o644
        )
        write_text(
            self.repo / "hosts/alpha/perms",
            "etc/wireguard/pub.txt root root 0644\n",
        )

        self.run_cinch(["-y", "push"])

        self.assertEqual(file_mode(self.root / "etc/plain.conf"), 0o644)
        self.assertEqual(file_mode(self.root / "root"), 0o700)
        self.assertEqual(file_mode(self.root / "root/secret"), 0o600)
        self.assertEqual(file_mode(self.root / "etc/wireguard"), 0o700)
        self.assertEqual(file_mode(self.root / "etc/wireguard/wg0.conf"), 0o600)
        self.assertEqual(file_mode(self.root / "etc/wireguard/up.sh"), 0o700)
        self.assertEqual(file_mode(self.root / "etc/wireguard/pub.txt"), 0o644)
        self.assertEqual(file_mode(self.root / f"home/{uname}/.ssh"), 0o700)
        self.assertEqual(file_mode(self.root / f"home/{uname}/.ssh/id"), 0o600)
        self.assertEqual(file_mode(self.root / f"home/{uname}/sub/.ssh/f"), 0o644)

        www_st = os.lstat(self.root / "srv/www/index.html")
        self.assertEqual((www_st.st_uid, www_st.st_gid), (self.other.pw_uid, self.other.pw_gid))
        self.assertEqual(file_mode(self.root / "srv/www/index.html"), 0o644)

        # R5: local cache stage is removed after send; host state and stage are 0700
        self.assertFalse((self.cache / "cinch/alpha/stage").exists())
        self.assertEqual(file_mode(self.root / STATE_REL), 0o700)
        self.assertEqual(file_mode(self.root / STATE_REL / "stage"), 0o700)

        # removing owner rule resets staged and installed owner back to root:root
        write_text(self.repo / "common/perms", "root root root 0600\n")
        self.run_cinch(["-y", "push"])
        www_st2 = os.lstat(self.root / "srv/www/index.html")
        self.assertEqual((www_st2.st_uid, www_st2.st_gid), (0, 0))

    def test_layers_groups_idempotency_and_conflicts(self):
        """R2, R6: later layer wins, groups work, second push is a no-op."""
        write_text(
            self.repo / "cinch.toml",
            (
                'hosts = ["router"]\n'
                'layers = ["common", "hosts/{host}"]\n'
                'state = "var/lib/cinch"\n'
                "\n"
                "[host.router]\n"
                'layers = ["common", "groups/openwrt", "missing/{host}", "hosts/{host}"]\n'
            ),
        )
        write_text(self.repo / "common/overlay/etc/cfg", "common\n")
        write_text(self.repo / "common/overlay/etc/only-common", "c\n")
        write_text(self.repo / "groups/openwrt/overlay/etc/cfg", "group\n")
        write_text(self.repo / "groups/openwrt/overlay/etc/grp", "g\n")
        write_text(self.repo / "hosts/router/overlay/etc/cfg", "host\n")

        first = self.run_cinch(["-y", "push"])
        self.assertIn("etc/cfg", first.stdout)
        self.assertEqual((self.root / "etc/cfg").read_text(), "host\n")
        self.assertEqual((self.root / "etc/grp").read_text(), "g\n")
        self.assertEqual((self.root / "etc/only-common").read_text(), "c\n")

        # touch checkout mtime and verify second push reports and changes nothing
        os.utime(self.repo / "hosts/router/overlay/etc/cfg", (1_500_000_000, 1_500_000_000))
        second = self.run_cinch(["-y", "push"])
        self.assertEqual(second.stdout.strip(), "")
        runs = self.run_cinch(["runs"]).stdout.strip().splitlines()
        self.assertEqual(len(runs), 1)

        # file vs dir conflict across layers must fail
        write_text(self.repo / "common/overlay/etc/conflict", "file\n")
        write_text(self.repo / "hosts/router/overlay/etc/conflict/sub", "dir\n")
        bad = self.run_cinch(["-y", "push"], check=False)
        self.assertNotEqual(bad.returncode, 0)

    def test_symlinks_preserved(self):
        """R3: symlinks are preserved and updated without dereferencing."""
        link_src = self.repo / "common/overlay/etc/active"
        link_src.parent.mkdir(parents=True, exist_ok=True)
        os.symlink("v1.conf", link_src)

        self.run_cinch(["-y", "push"])
        dst = self.root / "etc/active"
        self.assertTrue(dst.is_symlink())
        self.assertEqual(os.readlink(dst), "v1.conf")

        link_src.unlink()
        os.symlink("v2.conf", link_src)
        self.run_cinch(["-y", "push"])
        self.assertEqual(os.readlink(dst), "v2.conf")

    def test_hooks_trigger_env_and_failure(self):
        """R12, R13: hooks run once on change with clean env; failures skip rest."""
        log = self.tmp / "hook.log"
        write_text(self.repo / "common/overlay/etc/nftables.conf", "v1\n")
        write_text(self.repo / "common/overlay/etc/wireguard/sub/wg0.conf", "w1\n")
        write_text(
            self.repo / "common/toolbox/record-hook",
            (
                "#!/bin/sh\n"
                "read -r _unused || true\n"
                f"printf 'NAME=%s DRY=%s ROOT=%s HOST=%s PASS=%s LEAK=%s PWD=%s STAGE=%s CHANGED=%s\\n' "
                "\"$1\" \"$CINCH_DRYRUN\" \"$ROOT\" \"$HOST\" \"${TEST_PASS:-}\" \"${SECRET_LEAK:-}\" "
                "\"$(pwd)\" \"$STAGE\" \"$(printf '%s' \"$CHANGED\" | tr '\\n' ',')\" "
                f">> '{log}'\n"
            ),
            mode=0o755,
        )
        # duplicate hook line across layers should only run once
        write_text(
            self.repo / "common/hooks",
            (
                "etc/nftables.conf record-hook nft\n"
                "etc/wireguard/*   record-hook wg\n"
            ),
        )
        write_text(
            self.repo / "hosts/alpha/hooks",
            "etc/nftables.conf record-hook nft\n",
        )

        self.run_cinch(
            ["-y", "push"],
            extra_env={"TEST_PASS": "okval", "SECRET_LEAK": "nope"},
        )
        lines = log.read_text().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("NAME=nft DRY=0", lines[0])
        self.assertIn(f"ROOT={self.root} HOST=alpha", lines[0])
        self.assertIn("PASS=okval LEAK= ", lines[0])
        self.assertIn("CHANGED=etc/nftables.conf", lines[0])
        expected_stage = str(self.root / STATE_REL / "stage")
        self.assertIn(f"PWD={expected_stage} STAGE={expected_stage}", lines[0])
        self.assertIn("NAME=wg", lines[1])
        self.assertIn("etc/wireguard/sub/wg0.conf", lines[1])

        # unchanged nftables.conf must not re-trigger its hook
        log.unlink()
        write_text(self.repo / "common/overlay/etc/wireguard/sub/wg0.conf", "w2\n")
        self.run_cinch(["-y", "push"])
        lines2 = log.read_text().splitlines()
        self.assertEqual(len(lines2), 1)
        self.assertIn("NAME=wg", lines2[0])

        # failing hook stops run and lists later matching hooks as skipped
        log.unlink()
        write_text(self.repo / "common/overlay/etc/nftables.conf", "v2\n")
        write_text(
            self.repo / "common/hooks",
            (
                "etc/nftables.conf false\n"
                "etc/nftables.conf record-hook after-fail\n"
            ),
        )
        write_text(self.repo / "hosts/alpha/hooks", "")
        fail = self.run_cinch(["-y", "push"], check=False)
        self.assertNotEqual(fail.returncode, 0)
        self.assertFalse(log.exists())
        self.assertIn("skipped record-hook after-fail", fail.stdout)

    def test_dry_run_preview_and_no_root_changes(self):
        """R15, R16: -n and CINCH_DRYRUN=1 show diffs, run hooks with CINCH_DRYRUN=1, leave root untouched."""
        log = self.tmp / "dry.log"
        (self.root / "var/lib").mkdir(parents=True)
        write_text(self.root / "etc/nftables.conf", "old-line\n", 0o644)
        write_text(self.repo / "common/overlay/etc/nftables.conf", "new-line\n")
        write_text(self.repo / "common/overlay/etc/new.conf", "fresh\n")
        write_text(
            self.repo / "common/toolbox/dry-hook",
            f"#!/bin/sh\nprintf 'DRY=%s CHANGED=%s\\n' \"$CINCH_DRYRUN\" \"$CHANGED\" >> '{log}'\n",
            mode=0o755,
        )
        write_text(self.repo / "common/hooks", "etc/nftables.conf dry-hook\n")

        before = snapshot_tree(self.root, ignore_prefix=STATE_REL)
        res_flag = self.run_cinch(["-n", "push"])
        after_flag = snapshot_tree(self.root, ignore_prefix=STATE_REL)

        self.assertEqual(before, after_flag)
        self.assertIn("etc/nftables.conf", res_flag.stdout)
        self.assertIn("-old-line", res_flag.stdout)
        self.assertIn("+new-line", res_flag.stdout)
        self.assertIn("+fresh", res_flag.stdout)
        self.assertIn("would run dry-hook (etc/nftables.conf)", res_flag.stdout)
        self.assertEqual(log.read_text().strip(), "DRY=1 CHANGED=etc/nftables.conf")

        # CINCH_DRYRUN=1 env var matches -n
        log.unlink()
        res_env = self.run_cinch(["push"], extra_env={"CINCH_DRYRUN": "1"})
        self.assertEqual(before, snapshot_tree(self.root, ignore_prefix=STATE_REL))
        self.assertIn("would run dry-hook", res_env.stdout)
        self.assertEqual(log.read_text().strip(), "DRY=1 CHANGED=etc/nftables.conf")

    def test_rollback_and_runs(self):
        """R11: rollback restores content/owner/mode, removes created paths, runs hooks."""
        log = self.tmp / "rb.log"
        (self.root / "etc").mkdir(mode=0o750)
        os.chmod(self.root / "etc", 0o750)
        existing = self.root / "etc/app.conf"
        write_text(existing, "original\n", 0o640)
        os.chown(existing, self.other.pw_uid, self.other.pw_gid)

        write_text(self.repo / "common/overlay/etc/app.conf", "updated\n")
        write_text(self.repo / "common/overlay/etc/newdir/sub/created.txt", "c\n")
        write_text(
            self.repo / "common/toolbox/rb-hook",
            f"#!/bin/sh\nprintf '%s\\n' \"$CHANGED\" >> '{log}'\n",
            mode=0o755,
        )
        write_text(self.repo / "common/hooks", "etc/app.conf rb-hook\n")

        self.run_cinch(["-y", "push"])
        self.assertEqual(existing.read_text(), "updated\n")
        self.assertTrue((self.root / "etc/newdir/sub/created.txt").exists())

        # push a second change so we have two runs
        write_text(self.repo / "common/overlay/etc/app.conf", "third\n")
        self.run_cinch(["-y", "push"])
        runs_out = self.run_cinch(["runs"]).stdout.strip().splitlines()
        self.assertEqual(len(runs_out), 2)
        first_run_id = runs_out[0].split()[0]

        # rollback latest (run 2) restores "updated"
        log.unlink()
        self.run_cinch(["-y", "rollback"])
        self.assertEqual(existing.read_text(), "updated\n")
        self.assertIn("etc/app.conf", log.read_text())

        # rollback specific run 1 restores original content, owner, mode, and removes created paths
        log.unlink()
        self.run_cinch(["-y", "rollback", first_run_id])
        self.assertEqual(existing.read_text(), "original\n")
        st = os.lstat(existing)
        self.assertEqual((st.st_uid, st.st_gid), (self.other.pw_uid, self.other.pw_gid))
        self.assertEqual(file_mode(existing), 0o640)
        self.assertEqual(file_mode(self.root / "etc"), 0o750)
        self.assertFalse((self.root / "etc/newdir/sub/created.txt").exists())
        self.assertFalse((self.root / "etc/newdir/sub").exists())
        self.assertFalse((self.root / "etc/newdir").exists())
        self.assertIn("etc/app.conf", log.read_text())

    def test_stage_isolation_and_stage_command(self):
        """R8: host stage holds nothing from other hosts' layers."""
        write_text(self.repo / "common/overlay/etc/shared", "s\n")
        write_text(self.repo / "hosts/alpha/overlay/etc/alpha-only", "a\n")
        write_text(self.repo / "hosts/beta/overlay/etc/beta-only", "b\n")

        out_dir = self.tmp / "staged-alpha"
        self.run_cinch(["stage", "alpha", str(out_dir)])
        self.assertEqual(file_mode(out_dir), 0o700)
        self.assertTrue((out_dir / "files/etc/shared").exists())
        self.assertTrue((out_dir / "files/etc/alpha-only").exists())
        self.assertFalse((out_dir / "files/etc/beta-only").exists())
        self.assertTrue((out_dir / "cinch-host").exists())
        self.assertTrue((out_dir / "meta").exists())

    def test_local_transport(self):
        """R10: local host installs without ssh."""
        local_host = socket.gethostname().split(".")[0]
        write_text(self.repo / f"hosts/{local_host}/overlay/etc/local.conf", "loc\n")
        self.run_cinch(
            ["-y", "-H", local_host, "push"],
            extra_env={"CINCH_SSH": "/nonexistent-ssh-binary"},
        )
        self.assertEqual((self.root / "etc/local.conf").read_text(), "loc\n")

    def test_busybox_sh_installer(self):
        """R9: host installer works under busybox sh as well as dash."""
        busybox = shutil.which("busybox")
        if not busybox:
            self.skipTest("busybox not installed")
        sh_dir = self.tmp / "bb-bin"
        sh_dir.mkdir()
        os.symlink(busybox, sh_dir / "sh")
        bb_env = {"PATH": f"{sh_dir}:{os.environ['PATH']}"}

        write_text(self.repo / "common/overlay/etc/bb.conf", "v1\n")
        write_text(self.repo / "common/perms", "etc/bb.conf root root 0600\n")
        write_text(
            self.repo / "common/hooks",
            "etc/bb.conf printf 'bb-hook:%s\\n' \"$CHANGED\"\n",
        )

        preview = self.run_cinch(["-n", "push"], extra_env=bb_env)
        self.assertIn("would run", preview.stdout)
        self.assertFalse((self.root / "etc/bb.conf").exists())

        push = self.run_cinch(["-y", "push"], extra_env=bb_env)
        self.assertIn("bb-hook:etc/bb.conf", push.stdout)
        self.assertEqual(file_mode(self.root / "etc/bb.conf"), 0o600)

        self.run_cinch(["-y", "rollback"], extra_env=bb_env)
        self.assertFalse((self.root / "etc/bb.conf").exists())

    def test_edge_cases_globs_readonly_dir_and_rollback_safety(self):
        """test ? glob, readonly staged dirs across runs, dir mode rollback, and non-empty dir safety."""
        (self.root / "root").mkdir(mode=0o755)
        os.chmod(self.root / "root", 0o755)
        write_text(self.repo / "common/overlay/etc/wg0.conf", "k0\n")
        write_text(self.repo / "common/overlay/etc/wg10.conf", "k10\n")
        write_text(self.repo / "common/overlay/etc/ro/f", "r\n")
        write_text(self.repo / "common/overlay/root/s", "s\n")
        write_text(self.repo / "common/overlay/etc/keepdir/managed", "m\n")
        write_text(
            self.repo / "common/perms",
            (
                "etc/wg?.conf root root 0600\n"
                "etc/ro root root 0400\n"
                "root root root 0600\n"
            ),
        )

        self.run_cinch(["-y", "push"])
        self.assertEqual(file_mode(self.root / "etc/wg0.conf"), 0o600)
        self.assertEqual(file_mode(self.root / "etc/wg10.conf"), 0o644)
        self.assertEqual(file_mode(self.root / "etc/ro"), 0o500)
        self.assertEqual(file_mode(self.root / "etc/ro/f"), 0o400)
        self.assertEqual(file_mode(self.root / "root"), 0o700)

        # second push must cleanly remove previous 0500 stage dir in cache
        self.run_cinch(["-y", "push"])

        # add untracked file inside created dir; rollback must keep dir and untracked file
        write_text(self.root / "etc/keepdir/untracked", "stay\n")
        self.run_cinch(["-y", "rollback"])
        self.assertFalse((self.root / "etc/keepdir/managed").exists())
        self.assertEqual((self.root / "etc/keepdir/untracked").read_text(), "stay\n")
        self.assertEqual(file_mode(self.root / "root"), 0o755)

    def test_per_host_root_state_and_perms_inheritance(self):
        """test [host.<name>].root, [host.<name>].state, CLI --root override, and field-wise perms `-`."""
        oname = self.other.pw_name
        ogrp = grp.getgrgid(self.other.pw_gid).gr_name
        phone_root = self.tmp / "phone-root"
        alpha_root = self.tmp / "alpha-root"
        phone_root.mkdir()
        alpha_root.mkdir()

        write_text(
            self.repo / "cinch.toml",
            (
                'layers = ["common", "hosts/{host}"]\n'
                'state = "var/lib/cinch"\n'
                "\n"
                "[host.phone]\n"
                f'root = "{phone_root}"\n'
                'state = "var/cinch-phone"\n'
                "\n"
                "[host.alpha]\n"
                f'root = "{alpha_root}"\n'
            ),
        )
        write_text(self.repo / "common/overlay/etc/common.conf", "c\n")
        write_text(self.repo / "hosts/phone/overlay/etc/phone.conf", "a\n")
        write_text(self.repo / "hosts/alpha/overlay/srv/www/secret/tok", "s\n")
        write_text(
            self.repo / "common/perms",
            (
                f"srv/www {oname} {ogrp} -\n"
                "srv/www/secret - - 0600\n"
            ),
        )

        # multi-host push without --root uses per-host [host.<name>].root and state
        self.run_cinch(["-y", "-H", "phone,alpha", "push"], use_root=False)
        self.assertEqual((phone_root / "etc/phone.conf").read_text(), "a\n")
        self.assertTrue((phone_root / "var/cinch-phone/stage/cinch-host").exists())
        self.assertTrue((alpha_root / "var/lib/cinch/stage/cinch-host").exists())

        # field-wise perms inheritance: secret keeps www owner/group and gets 0600
        tok = alpha_root / "srv/www/secret/tok"
        st = os.lstat(tok)
        self.assertEqual((st.st_uid, st.st_gid), (self.other.pw_uid, self.other.pw_gid))
        self.assertEqual(file_mode(tok), 0o600)
        self.assertEqual(file_mode(alpha_root / "srv/www/secret"), 0o700)

        # runs and rollback honor per-host [host.<name>].root and state
        phone_runs = self.run_cinch(["-H", "phone", "runs"], use_root=False).stdout.strip().splitlines()
        self.assertEqual(len(phone_runs), 1)
        self.run_cinch(["-y", "-H", "phone", "rollback"], use_root=False)
        self.assertFalse((phone_root / "etc/phone.conf").exists())

        # CLI --root overrides [host.<name>].root
        self.run_cinch(["-y", "-H", "phone", "push"], use_root=True)
        self.assertEqual((self.root / "etc/phone.conf").read_text(), "a\n")

    def test_keep_runs_pruning(self):
        """test keep_runs prunes oldest runs after install and keep_runs = 0 disables pruning."""
        write_text(
            self.repo / "cinch.toml",
            (
                'hosts = ["alpha"]\n'
                'layers = ["common", "hosts/{host}"]\n'
                'state = "var/lib/cinch"\n'
                "keep_runs = 2\n"
            ),
        )
        for idx in range(1, 5):
            write_text(self.repo / "common/overlay/etc/ver", f"v{idx}\n")
            self.run_cinch(["-y", "push"])

        runs = self.run_cinch(["runs"]).stdout.strip().splitlines()
        self.assertEqual(len(runs), 2)
        kept_ids = [line.split()[0] for line in runs]
        on_disk = sorted(p.name for p in (self.root / STATE_REL / "runs").iterdir())
        self.assertEqual(on_disk, kept_ids)

        # keep_runs = 0 keeps all subsequent runs without pruning
        write_text(
            self.repo / "cinch.toml",
            (
                'hosts = ["alpha"]\n'
                'layers = ["common", "hosts/{host}"]\n'
                'state = "var/lib/cinch"\n'
                "keep_runs = 0\n"
            ),
        )
        write_text(self.repo / "common/overlay/etc/ver", "v5\n")
        self.run_cinch(["-y", "push"])
        runs2 = self.run_cinch(["runs"]).stdout.strip().splitlines()
        self.assertEqual(len(runs2), 3)

    def test_run_workflow_scripts_args_env_and_multihost(self):
        """test cinch run with layer overrides, args, multi-host, dry run, and errors."""
        (self.root / "var/lib").mkdir(parents=True)
        write_text(self.root / "etc/existing.conf", "keep\n", 0o644)
        write_text(self.repo / "common/overlay/etc/existing.conf", "unpushed\n")
        write_text(
            self.repo / "common/toolbox/helper",
            "#!/bin/sh\nprintf 'helper-ok'\n",
            mode=0o755,
        )
        write_text(
            self.repo / "common/toolbox/health",
            (
                "#!/bin/sh\n"
                "printf 'LAYER=common HOST=%s DRY=%s ROOT=%s PASS=%s LEAK=%s "
                "PWD=%s STAGE=%s H=%s ARGC=%s ARGS=%s\\n' "
                "\"$HOST\" \"$CINCH_DRYRUN\" \"$ROOT\" \"${TEST_PASS:-}\" \"${SECRET_LEAK:-}\" "
                "\"$(pwd)\" \"$STAGE\" \"$(helper)\" \"$#\" \"$*\"\n"
            ),
            mode=0o755,
        )
        write_text(
            self.repo / "hosts/beta/toolbox/health",
            "#!/bin/sh\nprintf 'LAYER=beta HOST=%s DRY=%s ARGS=%s\\n' \"$HOST\" \"$CINCH_DRYRUN\" \"$*\"\n",
            mode=0o755,
        )
        write_text(self.repo / "common/toolbox/noexec", "echo nope\n", mode=0o644)

        before = snapshot_tree(self.root, ignore_prefix=STATE_REL)
        res = self.run_cinch(
            ["run", "health", "--check", "-v", "two words"],
            extra_env={"TEST_PASS": "ok", "SECRET_LEAK": "bad"},
        )
        # run sends preview stage only; $ROOT outside state is untouched
        self.assertEqual(before, snapshot_tree(self.root, ignore_prefix=STATE_REL))
        expected_stage = str(self.root / STATE_REL / "preview")
        self.assertIn("LAYER=common HOST=alpha DRY=0", res.stdout)
        self.assertIn(f"ROOT={self.root} PASS=ok LEAK= ", res.stdout)
        self.assertIn(f"PWD={expected_stage} STAGE={expected_stage}", res.stdout)
        self.assertIn("H=helper-ok ARGC=3 ARGS=--check -v two words", res.stdout)

        # -n sets CINCH_DRYRUN=1 and -H runs each host's merged script
        multi = self.run_cinch(["-n", "-H", "alpha,beta", "run", "health", "--fast"])
        self.assertIn("LAYER=common HOST=alpha DRY=1", multi.stdout)
        self.assertIn("LAYER=beta HOST=beta DRY=1 ARGS=--fast", multi.stdout)

        # empty args work cleanly under busybox sh too
        busybox = shutil.which("busybox")
        if busybox:
            sh_dir = self.tmp / "bb-run-bin"
            sh_dir.mkdir()
            os.symlink(busybox, sh_dir / "sh")
            bb_env = {"PATH": f"{sh_dir}:{os.environ['PATH']}"}
            bb_res = self.run_cinch(["-H", "beta", "run", "health"], extra_env=bb_env)
            self.assertIn("LAYER=beta HOST=beta DRY=0 ARGS=", bb_res.stdout)

        # missing, non-executable, and traversal script names must fail
        for bad_name in ("nosuch", "noexec", "../cinch-host"):
            bad = self.run_cinch(["run", bad_name], check=False)
            self.assertNotEqual(bad.returncode, 0, f"expected failure for {bad_name}")

    def test_rollback_dry_run_changes_nothing(self):
        """bug 1: -n rollback and CINCH_DRYRUN=1 rollback preview without changing root."""
        log = self.tmp / "rb-dry.log"
        (self.root / "var/lib").mkdir(parents=True)
        write_text(self.root / "etc/app.conf", "v1\n", 0o644)
        write_text(self.repo / "common/overlay/etc/app.conf", "v2\n")
        write_text(self.repo / "common/overlay/etc/new.conf", "created\n")
        write_text(
            self.repo / "common/toolbox/rb-dry-hook",
            f"#!/bin/sh\nprintf 'DRY=%s CHANGED=%s\\n' \"$CINCH_DRYRUN\" \"$CHANGED\" >> '{log}'\n",
            mode=0o755,
        )
        write_text(self.repo / "common/hooks", "etc/app.conf rb-dry-hook\n")

        self.run_cinch(["-y", "push"])
        log.unlink()
        before = snapshot_tree(self.root, ignore_prefix=STATE_REL)

        res_flag = self.run_cinch(["-n", "rollback"])
        self.assertEqual(before, snapshot_tree(self.root, ignore_prefix=STATE_REL))
        self.assertIn("would roll back", res_flag.stdout)
        self.assertIn("etc/app.conf", res_flag.stdout)
        self.assertIn("would remove etc/new.conf", res_flag.stdout)
        self.assertEqual(log.read_text().strip(), "DRY=1 CHANGED=etc/app.conf")

        log.unlink()
        res_env = self.run_cinch(["rollback"], extra_env={"CINCH_DRYRUN": "1"})
        self.assertEqual(before, snapshot_tree(self.root, ignore_prefix=STATE_REL))
        self.assertIn("would roll back", res_env.stdout)
        self.assertEqual(log.read_text().strip(), "DRY=1 CHANGED=etc/app.conf")

        # real rollback afterwards still restores cleanly
        self.run_cinch(["-y", "rollback"])
        self.assertEqual((self.root / "etc/app.conf").read_text(), "v1\n")
        self.assertFalse((self.root / "etc/new.conf").exists())

    def test_rollback_same_second_same_length_file(self):
        """bug 2: rollback restores file even when size and mtime match backup."""
        target = self.root / "etc/same.conf"
        write_text(target, "aaaa\n", 0o644)
        write_text(self.repo / "common/overlay/etc/same.conf", "bbbb\n")

        self.run_cinch(["-y", "push"])
        self.assertEqual(target.read_text(), "bbbb\n")

        # force identical mtime between installed file and backup to deterministically hit the bug
        runs_dir = self.root / STATE_REL / "runs"
        run_dir = next(runs_dir.iterdir())
        bak_file = run_dir / "backup/etc/same.conf"
        bak_st = os.lstat(bak_file)
        os.utime(target, ns=(bak_st.st_atime_ns, bak_st.st_mtime_ns))

        self.run_cinch(["-y", "rollback"])
        self.assertEqual(target.read_text(), "aaaa\n")

    def test_stage_refuses_non_stage_existing_dir(self):
        """bug 3: cinch stage refuses an existing non-empty dir without a stage marker."""
        victim = self.tmp / "victim"
        victim.mkdir(mode=0o755)
        os.chmod(victim, 0o755)
        sentinel = victim / "sentinel.txt"
        write_text(sentinel, "keep me\n", 0o644)

        write_text(self.repo / "common/overlay/etc/a.conf", "a\n")
        res = self.run_cinch(["stage", "alpha", str(victim)], check=False)
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(sentinel.read_text(), "keep me\n")
        self.assertEqual(file_mode(victim), 0o755)

        # empty directory and previously staged directory both succeed
        empty_dir = self.tmp / "empty-stage"
        empty_dir.mkdir()
        self.run_cinch(["stage", "alpha", str(empty_dir)])
        self.assertTrue((empty_dir / "files/etc/a.conf").exists())
        self.run_cinch(["stage", "alpha", str(empty_dir)])
        self.assertTrue((empty_dir / "files/etc/a.conf").exists())

    def test_rollback_marker_and_runs_status(self):
        """rollback marks undone runs, skips them on repeat, and shows status in runs."""
        write_text(self.root / "etc/f", "v0\n", 0o644)
        write_text(self.repo / "common/overlay/etc/f", "v1\n")
        self.run_cinch(["-y", "push"])
        write_text(self.repo / "common/overlay/etc/f", "v2\n")
        self.run_cinch(["-y", "push"])

        runs = self.run_cinch(["runs"]).stdout.strip().splitlines()
        run1, run2 = runs[0].split()[0], runs[1].split()[0]

        # dry-run rollback must not mark run2 rolled back
        self.run_cinch(["-n", "rollback"])
        self.assertNotIn("rolled-back", self.run_cinch(["runs"]).stdout)

        # first rollback undoes run2; explicit repeat of run2 is rejected
        self.run_cinch(["-y", "rollback"])
        self.assertEqual((self.root / "etc/f").read_text(), "v1\n")
        runs_after = self.run_cinch(["runs"]).stdout.strip().splitlines()
        self.assertNotIn("rolled-back", runs_after[0])
        self.assertIn("rolled-back", runs_after[1])
        again = self.run_cinch(["-y", "rollback", run2], check=False)
        self.assertNotEqual(again.returncode, 0)

        # second no-arg rollback skips run2 and undoes run1
        self.run_cinch(["-y", "rollback"])
        self.assertEqual((self.root / "etc/f").read_text(), "v0\n")
        self.assertIn(run1, self.run_cinch(["runs"]).stdout)

        # third rollback fails because all runs are rolled back
        none_left = self.run_cinch(["-y", "rollback"], check=False)
        self.assertNotEqual(none_left.returncode, 0)

    def test_rollback_uses_snapshotted_hooks(self):
        """rollback uses hooks and scripts snapshotted with the run, not a newer stage."""
        log = self.tmp / "snap-hook.log"
        write_text(self.root / "etc/app.conf", "v0\n", 0o644)
        write_text(self.repo / "common/overlay/etc/app.conf", "v1\n")
        write_text(
            self.repo / "common/toolbox/snap-hook",
            f"#!/bin/sh\nprintf 'HOOK=v1\\n' >> '{log}'\n",
            mode=0o755,
        )
        write_text(self.repo / "common/hooks", "etc/app.conf snap-hook\n")
        self.run_cinch(["-y", "push"])

        # overwrite host stage via -n push with a newer hook version
        log.unlink()
        write_text(self.repo / "common/overlay/etc/app.conf", "v2\n")
        write_text(
            self.repo / "common/toolbox/snap-hook",
            f"#!/bin/sh\nprintf 'HOOK=v2\\n' >> '{log}'\n",
            mode=0o755,
        )
        self.run_cinch(["-n", "push"])

        log.unlink()
        self.run_cinch(["-y", "rollback"])
        self.assertEqual(log.read_text().strip(), "HOOK=v1")

    def test_host_lock_and_cache_cleanup(self):
        """host lock blocks concurrent runs without removing foreign lock; cache is cleaned."""
        write_text(self.repo / "common/overlay/etc/a", "a\n")
        write_text(
            self.repo / "common/toolbox/ping",
            "#!/bin/sh\nprintf 'pong\\n'\n",
            mode=0o755,
        )
        lock_dir = self.root / STATE_REL / "lock"
        lock_dir.mkdir(parents=True)

        blocked = self.run_cinch(["-y", "push"], check=False)
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("locked", blocked.stderr)
        self.assertTrue(lock_dir.exists())
        # cache stage must be cleaned even when host execution fails
        self.assertFalse((self.cache / "cinch/alpha/stage").exists())

        lock_dir.rmdir()
        self.run_cinch(["-y", "push"])
        self.assertFalse(lock_dir.exists())
        self.assertFalse((self.cache / "cinch/alpha/stage").exists())

        self.run_cinch(["run", "ping"])
        self.assertFalse(lock_dir.exists())
        self.assertFalse((self.cache / "cinch/alpha/stage").exists())

    def test_preview_shows_private_file_diffs(self):
        """preview and rollback-preview show diff -u for non-world-readable files."""
        (self.root / "var/lib").mkdir(parents=True)
        write_text(self.root / "etc/wireguard/wg0.conf", "OLD_PRIVATE_KEY\n", 0o600)
        write_text(self.root / "etc/public.conf", "old-public\n", 0o644)
        write_text(self.repo / "common/overlay/etc/wireguard/wg0.conf", "NEW_PRIVATE_KEY\n")
        write_text(self.repo / "common/overlay/etc/public.conf", "new-public\n")
        write_text(self.repo / "common/perms", "etc/wireguard root root 0600\n")

        prev = self.run_cinch(["-n", "push"])
        self.assertIn("etc/wireguard/wg0.conf", prev.stdout)
        self.assertNotIn("diff skipped for private file", prev.stdout)
        self.assertIn("-OLD_PRIVATE_KEY", prev.stdout)
        self.assertIn("+NEW_PRIVATE_KEY", prev.stdout)
        self.assertIn("-old-public", prev.stdout)
        self.assertIn("+new-public", prev.stdout)

        self.run_cinch(["-y", "push"])
        rb_prev = self.run_cinch(["-n", "rollback"])
        self.assertNotIn("diff skipped for private file", rb_prev.stdout)
        self.assertIn("-NEW_PRIVATE_KEY", rb_prev.stdout)
        self.assertIn("+OLD_PRIVATE_KEY", rb_prev.stdout)
        self.assertIn("+old-public", rb_prev.stdout)

    def test_cli_flag_parsing(self):
        """clap parses --flag=value, attached -C, flags after subcommands, --version, and subcommand --help."""
        write_text(self.repo / "common/overlay/etc/hello", "hi\n")
        write_text(
            self.repo / "common/toolbox/echo-args",
            "#!/bin/sh\nprintf 'HOST=%s DRY=%s ARGS=%s\\n' \"$HOST\" \"$CINCH_DRYRUN\" \"$*\"\n",
            mode=0o755,
        )

        # --version and subcommand --help
        ver = subprocess.run(
            [str(BIN_PATH), "--version"], capture_output=True, text=True, check=False
        )
        self.assertEqual(ver.returncode, 0, ver.stderr)
        self.assertIn("cinch", ver.stdout)

        sub_help = subprocess.run(
            [str(BIN_PATH), "push", "--help"], capture_output=True, text=True, check=False
        )
        self.assertEqual(sub_help.returncode, 0, sub_help.stderr)
        self.assertIn("push", sub_help.stdout.lower())

        # --flag=value and attached -C<repo> with -n after subcommand
        env = os.environ.copy()
        env["CINCH_SSH"] = str(self.ssh_stub)
        env["XDG_CACHE_HOME"] = str(self.cache)
        prev = subprocess.run(
            [str(BIN_PATH), f"-C{self.repo}", f"--root={self.root}", "push", "-n", "-Halpha"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(prev.returncode, 0, prev.stderr)
        self.assertIn("etc/hello", prev.stdout)
        self.assertFalse((self.root / "etc/hello").exists())

        # -n and -H after `run` before tool name work for single and multi-host
        single = self.run_cinch(["run", "-n", "-H", "alpha", "echo-args", "--flag", "-v"])
        self.assertIn("HOST=alpha DRY=1 ARGS=--flag -v", single.stdout)

        # -n after the script name belongs to the script, not cinch's global --dry-run
        script_flag = self.run_cinch(["run", "echo-args", "-n"])
        self.assertIn("HOST=alpha DRY=0 ARGS=-n", script_flag.stdout)

        multi = self.run_cinch(["run", "-n", "--hosts=alpha,beta", "echo-args", "--fast", "-n"])
        self.assertIn("HOST=alpha DRY=1 ARGS=--fast -n", multi.stdout)
        self.assertIn("HOST=beta DRY=1 ARGS=--fast -n", multi.stdout)

    def test_depends_merged_into_stage_for_tools(self):
        """layer depends/ files merge into $STAGE/depends/ for tools like provision."""
        write_text(self.repo / "common/depends/base", "rsync\n# comment\nvim\n")
        write_text(self.repo / "hosts/alpha/depends/boot", "dropbear-initramfs\n")
        write_text(
            self.repo / "common/toolbox/show-depends",
            "#!/bin/sh\nset -eu\ncat \"$STAGE\"/depends/* | grep -v '^#' | sort\n",
            mode=0o755,
        )

        res = self.run_cinch(["run", "show-depends"])
        self.assertEqual(res.stdout.splitlines(), ["dropbear-initramfs", "rsync", "vim"])

    def test_offline_cinch_host_and_preview_stage_isolation(self):
        """cinch-host redeploys/rolls back/runs tools offline; -n push and run do not clobber stage/."""
        log = self.tmp / "offline.log"
        write_text(self.repo / "common/overlay/etc/app.conf", "v1\n")
        write_text(
            self.repo / "common/toolbox/ping",
            f"#!/bin/sh\nprintf 'PING DRY=%s ARGS=%s\\n' \"$CINCH_DRYRUN\" \"$*\" >> '{log}'\n",
            mode=0o755,
        )
        write_text(
            self.repo / "common/toolbox/on-change",
            f"#!/bin/sh\nprintf 'HOOK DRY=%s CHANGED=%s\\n' \"$CINCH_DRYRUN\" \"$CHANGED\" >> '{log}'\n",
            mode=0o755,
        )
        write_text(self.repo / "common/hooks", "etc/app.conf on-change\n")

        self.run_cinch(["-y", "push"])
        self.assertEqual((self.root / "etc/app.conf").read_text(), "v1\n")

        # unpushed edit previewed via -n push and `cinch run` must not touch stage/
        write_text(self.repo / "common/overlay/etc/app.conf", "unpushed-v2\n")
        self.run_cinch(["-n", "push"])
        self.run_cinch(["run", "ping", "from-control"])

        # simulate local drift on the host, then invoke cached cinch-host offline with zero extra args
        write_text(self.root / "etc/app.conf", "hand-edited\n", 0o644)
        host_bin = self.root / STATE_REL / "stage/cinch-host"
        log.unlink()

        dry = subprocess.run(
            [str(host_bin), "-n", "push"], capture_output=True, text=True, check=False
        )
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("-hand-edited", dry.stdout)
        self.assertIn("+v1", dry.stdout)
        self.assertNotIn("unpushed-v2", dry.stdout)
        self.assertEqual((self.root / "etc/app.conf").read_text(), "hand-edited\n")
        self.assertEqual(log.read_text().strip(), "HOOK DRY=1 CHANGED=etc/app.conf")

        log.unlink()
        reapply = subprocess.run(
            [str(host_bin), "-y", "push"], capture_output=True, text=True, check=False
        )
        self.assertEqual(reapply.returncode, 0, reapply.stderr)
        self.assertEqual((self.root / "etc/app.conf").read_text(), "v1\n")
        self.assertEqual(log.read_text().strip(), "HOOK DRY=0 CHANGED=etc/app.conf")

        # offline runs, run <tool>, and rollback all work with zero extra args
        runs = subprocess.run(
            [str(host_bin), "runs"], capture_output=True, text=True, check=False
        )
        self.assertEqual(runs.returncode, 0, runs.stderr)
        self.assertEqual(len(runs.stdout.strip().splitlines()), 2)

        log.unlink()
        tool = subprocess.run(
            [str(host_bin), "-n", "run", "ping", "--local"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(tool.returncode, 0, tool.stderr)
        self.assertEqual(log.read_text().strip(), "PING DRY=1 ARGS=--local")

        rb = subprocess.run(
            [str(host_bin), "-y", "rollback"], capture_output=True, text=True, check=False
        )
        self.assertEqual(rb.returncode, 0, rb.stderr)
        self.assertEqual((self.root / "etc/app.conf").read_text(), "hand-edited\n")

    def test_interactive_prompts_and_batch_mode(self):
        """push, rollback, and run prompt by default; -y and CINCH_BATCH=1 skip prompts."""
        log = self.tmp / "prompt.log"
        write_text(self.root / "etc/app.conf", "v0\n", 0o644)
        write_text(self.repo / "common/overlay/etc/app.conf", "v1\n")
        write_text(
            self.repo / "common/toolbox/on-change",
            (
                "#!/bin/sh\n"
                f"printf 'HOOK DRY=%s BATCH=%s\\n' \"$CINCH_DRYRUN\" \"$CINCH_BATCH\" >> '{log}'\n"
            ),
            mode=0o755,
        )
        write_text(
            self.repo / "common/toolbox/mutator",
            (
                "#!/bin/sh\n"
                "set -eu\n"
                f"printf 'TOOL DRY=%s BATCH=%s ARGS=%s\\n' \"$CINCH_DRYRUN\" \"$CINCH_BATCH\" \"$*\" >> '{log}'\n"
                "if [ \"${CINCH_BATCH:-0}\" != 1 ]; then\n"
                "    printf 'proceed? [y/N] ' >&2\n"
                "    IFS= read -r ans || exit 1\n"
                "    case \"$ans\" in y|Y) ;; *) exit 1 ;; esac\n"
                "fi\n"
                "printf 'applied\\n'\n"
            ),
            mode=0o755,
        )
        write_text(self.repo / "common/hooks", "etc/app.conf on-change\n")

        # establish an initial cached stage with v1 using -y
        self.run_cinch(["-y", "push"])
        self.assertEqual((self.root / "etc/app.conf").read_text(), "v1\n")
        self.assertEqual(log.read_text().strip(), "HOOK DRY=0 BATCH=1")

        # no-op push without -y must not prompt, exits 0 on EOF, and refreshes stage/ (dropping stale dirs)
        stale_tools = self.root / STATE_REL / "stage/tools"
        stale_tools.mkdir(parents=True)
        write_text(stale_tools / "old", "stale\n")
        noop = self.run_cinch(["push"], stdin_text="")
        self.assertEqual(noop.stdout.strip(), "")
        self.assertFalse(stale_tools.exists())
        self.assertTrue((self.root / STATE_REL / "stage/toolbox/mutator").exists())

        # edit to v2: push without -y previews and aborts on 'n' or EOF without touching root or stage/
        log.unlink()
        write_text(self.repo / "common/overlay/etc/app.conf", "v2\n")
        declined = self.run_cinch(["push"], stdin_text="n\n", check=False)
        self.assertNotEqual(declined.returncode, 0)
        self.assertIn("-v1", declined.stdout)
        self.assertIn("+v2", declined.stdout)
        self.assertIn("apply changes? [Y/n]", declined.stderr)
        self.assertEqual((self.root / "etc/app.conf").read_text(), "v1\n")
        self.assertEqual(
            (self.root / STATE_REL / "stage/files/etc/app.conf").read_text(), "v1\n"
        )
        self.assertEqual(log.read_text().strip(), "HOOK DRY=1 BATCH=0")

        eof_push = self.run_cinch(["push"], stdin_text="", check=False)
        self.assertNotEqual(eof_push.returncode, 0)
        self.assertEqual((self.root / "etc/app.conf").read_text(), "v1\n")

        # pressing enter defaults to yes, promotes stage/, applies v2, and runs hooks with CINCH_BATCH=1
        log.unlink()
        accepted = self.run_cinch(["push"], stdin_text="\n")
        self.assertIn("+v2", accepted.stdout)
        self.assertEqual((self.root / "etc/app.conf").read_text(), "v2\n")
        self.assertEqual(
            (self.root / STATE_REL / "stage/files/etc/app.conf").read_text(), "v2\n"
        )
        self.assertEqual(
            log.read_text().splitlines(),
            ["HOOK DRY=1 BATCH=0", "HOOK DRY=0 BATCH=1"],
        )

        # rollback without -y prompts; 'n' aborts without changing root or marking rolled_back
        log.unlink()
        rb_no = self.run_cinch(["rollback"], stdin_text="n\n", check=False)
        self.assertNotEqual(rb_no.returncode, 0)
        self.assertIn("roll back", rb_no.stderr)
        self.assertEqual((self.root / "etc/app.conf").read_text(), "v2\n")
        self.assertNotIn("rolled-back", self.run_cinch(["runs"]).stdout)

        # rollback answering 'y' restores v1 and runs hooks with CINCH_BATCH=1
        log.unlink()
        self.run_cinch(["rollback"], stdin_text="y\n")
        self.assertEqual((self.root / "etc/app.conf").read_text(), "v1\n")
        self.assertEqual(
            log.read_text().splitlines(),
            ["HOOK DRY=1 BATCH=0", "HOOK DRY=0 BATCH=1"],
        )

        # CINCH_BATCH=1 env var matches -y for push and rollback
        write_text(self.repo / "common/overlay/etc/app.conf", "v3\n")
        self.run_cinch(["push"], extra_env={"CINCH_BATCH": "1"})
        self.assertEqual((self.root / "etc/app.conf").read_text(), "v3\n")
        self.run_cinch(["rollback"], extra_env={"CINCH_BATCH": "1"})
        self.assertEqual((self.root / "etc/app.conf").read_text(), "v1\n")

        # cinch run passes CINCH_BATCH=0 by default, CINCH_BATCH=1 with -y or env;
        # -y after tool name belongs to the tool, not cinch
        log.unlink()
        run_no = self.run_cinch(["run", "mutator"], stdin_text="n\n", check=False)
        self.assertNotEqual(run_no.returncode, 0)
        run_yes = self.run_cinch(["run", "mutator"], stdin_text="y\n")
        self.assertIn("applied", run_yes.stdout)
        run_batch = self.run_cinch(["run", "-y", "mutator", "--opt"])
        self.assertIn("applied", run_batch.stdout)
        run_tool_flag = self.run_cinch(["run", "mutator", "-y"], stdin_text="y\n")
        self.assertIn("applied", run_tool_flag.stdout)
        self.assertEqual(
            log.read_text().splitlines(),
            [
                "TOOL DRY=0 BATCH=0 ARGS=",
                "TOOL DRY=0 BATCH=0 ARGS=",
                "TOOL DRY=0 BATCH=1 ARGS=--opt",
                "TOOL DRY=0 BATCH=0 ARGS=-y",
            ],
        )

        # offline cinch-host prompts without -y and runs non-interactively with -y
        write_text(self.root / "etc/app.conf", "drift\n", 0o644)
        host_bin = self.root / STATE_REL / "stage/cinch-host"
        off_no = subprocess.run(
            [str(host_bin), "push"], input="n\n", capture_output=True, text=True, check=False
        )
        self.assertNotEqual(off_no.returncode, 0)
        self.assertEqual((self.root / "etc/app.conf").read_text(), "drift\n")
        off_yes = subprocess.run(
            [str(host_bin), "-y", "push"], input="", capture_output=True, text=True, check=False
        )
        self.assertEqual(off_yes.returncode, 0, off_yes.stderr)
        self.assertEqual((self.root / "etc/app.conf").read_text(), "v3\n")

    def test_default_hosts_and_hosts_flag(self):
        """hosts = [...] in cinch.toml sets default targets; -H/--hosts limits to a subset; error if neither."""
        alpha_root = self.tmp / "alpha-root"
        beta_root = self.tmp / "beta-root"
        gamma_root = self.tmp / "gamma-root"
        alpha_root.mkdir()
        beta_root.mkdir()
        gamma_root.mkdir()

        write_text(self.repo / "common/overlay/etc/shared", "ok\n")
        write_text(self.repo / "hosts/alpha/overlay/etc/id", "alpha\n")
        write_text(self.repo / "hosts/beta/overlay/etc/id", "beta\n")
        write_text(self.repo / "hosts/gamma/overlay/etc/id", "gamma\n")
        write_text(
            self.repo / "common/toolbox/whoami-host",
            "#!/bin/sh\nprintf 'HOST=%s ARGS=%s\\n' \"$HOST\" \"$*\"\n",
            mode=0o755,
        )

        # omitting hosts = [...] and --hosts fails clearly
        write_text(
            self.repo / "cinch.toml",
            (
                'layers = ["common", "hosts/{host}"]\n'
                'state = "var/lib/cinch"\n'
                f'[host.alpha]\nroot = "{alpha_root}"\n'
                f'[host.beta]\nroot = "{beta_root}"\n'
                f'[host.gamma]\nroot = "{gamma_root}"\n'
            ),
        )
        missing = self.run_cinch(["-y", "push"], use_root=False, check=False)
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("no hosts configured", missing.stderr)

        # explicit hosts = ["alpha", "beta"] makes push/run/runs/rollback default to alpha and beta (not gamma)
        write_text(
            self.repo / "cinch.toml",
            (
                'hosts = ["alpha", "beta"]\n'
                'layers = ["common", "hosts/{host}"]\n'
                'state = "var/lib/cinch"\n'
                f'[host.alpha]\nroot = "{alpha_root}"\n'
                f'[host.beta]\nroot = "{beta_root}"\n'
                f'[host.gamma]\nroot = "{gamma_root}"\n'
            ),
        )
        self.run_cinch(["-y", "push"], use_root=False)
        self.assertEqual((alpha_root / "etc/id").read_text(), "alpha\n")
        self.assertEqual((beta_root / "etc/id").read_text(), "beta\n")
        self.assertFalse((gamma_root / "etc/id").exists())

        # default run executes across configured hosts without specifying --hosts
        all_run = self.run_cinch(["run", "whoami-host", "--flag", "-H", "passthrough"], use_root=False)
        self.assertEqual(
            all_run.stdout.splitlines(),
            [
                "HOST=alpha ARGS=--flag -H passthrough",
                "HOST=beta ARGS=--flag -H passthrough",
            ],
        )

        # --hosts and -H limit to a subset (comma-separated or repeated), and can target non-default gamma
        sub_run = self.run_cinch(["-H", "beta,gamma", "run", "whoami-host", "hi"], use_root=False)
        self.assertEqual(
            sub_run.stdout.splitlines(),
            ["HOST=beta ARGS=hi", "HOST=gamma ARGS=hi"],
        )
        rep_run = self.run_cinch(
            ["run", "--hosts", "alpha", "--hosts", "gamma", "whoami-host"], use_root=False
        )
        self.assertEqual(
            rep_run.stdout.splitlines(),
            ["HOST=alpha ARGS=", "HOST=gamma ARGS="],
        )

        # multi-host runs prefixes each host; rollback defaults to all configured hosts
        runs_all = self.run_cinch(["runs"], use_root=False).stdout.splitlines()
        self.assertEqual(len(runs_all), 2)
        self.assertTrue(runs_all[0].startswith("alpha: "))
        self.assertTrue(runs_all[1].startswith("beta: "))

        # rollback with a specific run id rejects multiple hosts
        bad_rb = self.run_cinch(["-y", "rollback", "20260101T000000Z"], use_root=False, check=False)
        self.assertNotEqual(bad_rb.returncode, 0)

        # rollback without run id rolls back all configured hosts
        rb_all = self.run_cinch(["-y", "rollback"], use_root=False)
        self.assertFalse((alpha_root / "etc/id").exists())
        self.assertFalse((beta_root / "etc/id").exists())
        self.assertIn("cinch: alpha: rolling back", rb_all.stderr)
        self.assertIn("cinch: beta: rolling back", rb_all.stderr)
        self.assertIn("cinch: alpha: staging", all_run.stderr)
        self.assertIn("cinch: alpha: syncing", all_run.stderr)
        self.assertIn("cinch: alpha: running whoami-host", all_run.stderr)
        self.assertIn("cinch: beta: running whoami-host", all_run.stderr)

    def test_tasks_operations(self):
        """tasks and [host.<name>].tasks run configured operations per host when no subcommand is given."""
        alpha_root = self.tmp / "alpha-root"
        beta_root = self.tmp / "beta-root"
        alpha_root.mkdir()
        beta_root.mkdir()
        log = self.tmp / "events.log"

        write_text(self.repo / "common/overlay/etc/marker", "v1\n")
        write_text(
            self.repo / "common/toolbox/log-push",
            (
                "#!/bin/sh\n"
                "set -eu\n"
                f"printf '%s:push:DRY=%s:BATCH=%s\\n' \"$HOST\" \"$CINCH_DRYRUN\" \"$CINCH_BATCH\" >> '{log}'\n"
            ),
            mode=0o755,
        )
        write_text(
            self.repo / "common/hooks",
            "etc/marker log-push\n",
        )
        write_text(
            self.repo / "common/toolbox/update",
            (
                "#!/bin/sh\n"
                "set -eu\n"
                "present=no\n"
                "if [ -f \"$ROOT/etc/marker\" ]; then present=yes; fi\n"
                f"printf '%s:update:DRY=%s:BATCH=%s:MARKER=%s:ARGC=%s:ARGS=%s\\n' "
                f"\"$HOST\" \"$CINCH_DRYRUN\" \"$CINCH_BATCH\" \"$present\" \"$#\" \"$*\" >> '{log}'\n"
                "if [ \"${1:-}\" = --fail-alpha ] && [ \"$HOST\" = alpha ]; then exit 1; fi\n"
            ),
            mode=0o755,
        )

        # without tasks in cinch.toml, bare cinch errors clearly
        write_text(
            self.repo / "cinch.toml",
            (
                'hosts = ["alpha", "beta"]\n'
                'layers = ["common", "hosts/{host}"]\n'
                'state = "var/lib/cinch"\n'
                f'[host.alpha]\nroot = "{alpha_root}"\n'
                f'[host.beta]\nroot = "{beta_root}"\n'
            ),
        )
        no_tasks = self.run_cinch([], use_root=False, check=False)
        self.assertNotEqual(no_tasks.returncode, 0)
        self.assertIn("tasks", no_tasks.stderr)

        # tasks supports both command strings and argv arrays (preserving spaces in args)
        write_text(
            self.repo / "cinch.toml",
            (
                'hosts = ["alpha", "beta"]\n'
                'tasks = ["push", ["run", "update", "--msg", "two words"]]\n'
                'layers = ["common", "hosts/{host}"]\n'
                'state = "var/lib/cinch"\n'
                f'[host.alpha]\nroot = "{alpha_root}"\n'
                f'[host.beta]\nroot = "{beta_root}"\n'
            ),
        )
        self.run_cinch(["-n"], use_root=False)
        self.assertFalse((alpha_root / "etc/marker").exists())
        self.assertFalse((beta_root / "etc/marker").exists())
        self.assertEqual(
            log.read_text().splitlines(),
            [
                "alpha:push:DRY=1:BATCH=0",
                "alpha:update:DRY=1:BATCH=0:MARKER=no:ARGC=2:ARGS=--msg two words",
                "beta:push:DRY=1:BATCH=0",
                "beta:update:DRY=1:BATCH=0:MARKER=no:ARGC=2:ARGS=--msg two words",
            ],
        )

        # bare cinch -y runs push then update on alpha, then push then update on beta
        log.unlink()
        self.run_cinch(["-y"], use_root=False)
        self.assertEqual((alpha_root / "etc/marker").read_text(), "v1\n")
        self.assertEqual((beta_root / "etc/marker").read_text(), "v1\n")
        self.assertEqual(
            log.read_text().splitlines(),
            [
                "alpha:push:DRY=0:BATCH=1",
                "alpha:update:DRY=0:BATCH=1:MARKER=yes:ARGC=2:ARGS=--msg two words",
                "beta:push:DRY=0:BATCH=1",
                "beta:update:DRY=0:BATCH=1:MARKER=yes:ARGC=2:ARGS=--msg two words",
            ],
        )

        # interactive bare cinch: declining push on alpha stops before update and before beta
        log.unlink()
        write_text(self.repo / "common/overlay/etc/marker", "v2\n")
        declined = self.run_cinch([], use_root=False, stdin_text="n\n", check=False)
        self.assertNotEqual(declined.returncode, 0)
        self.assertEqual((alpha_root / "etc/marker").read_text(), "v1\n")
        self.assertEqual((beta_root / "etc/marker").read_text(), "v1\n")
        self.assertEqual(log.read_text().splitlines(), ["alpha:push:DRY=1:BATCH=0"])

        # [host.<name>].tasks overrides global tasks; -H limits hosts
        log.unlink()
        write_text(
            self.repo / "cinch.toml",
            (
                'hosts = ["alpha", "beta"]\n'
                'tasks = ["push", "run update --all"]\n'
                'layers = ["common", "hosts/{host}"]\n'
                'state = "var/lib/cinch"\n'
                f'[host.alpha]\nroot = "{alpha_root}"\n'
                f'[host.beta]\nroot = "{beta_root}"\ntasks = ["push"]\n'
            ),
        )
        self.run_cinch(["-y"], use_root=False)
        self.assertEqual((alpha_root / "etc/marker").read_text(), "v2\n")
        self.assertEqual((beta_root / "etc/marker").read_text(), "v2\n")
        self.assertEqual(
            log.read_text().splitlines(),
            [
                "alpha:push:DRY=0:BATCH=1",
                "alpha:update:DRY=0:BATCH=1:MARKER=yes:ARGC=1:ARGS=--all",
                "beta:push:DRY=0:BATCH=1",
            ],
        )

        # -H with tasks runs only on the requested subset
        log.unlink()
        self.run_cinch(["-y", "-H", "alpha"], use_root=False)
        self.assertEqual(
            log.read_text().splitlines(),
            ["alpha:update:DRY=0:BATCH=1:MARKER=yes:ARGC=1:ARGS=--all"],
        )

        # failing operation on alpha stops before beta
        log.unlink()
        write_text(
            self.repo / "cinch.toml",
            (
                'hosts = ["alpha", "beta"]\n'
                'tasks = ["run update --fail-alpha"]\n'
                'layers = ["common", "hosts/{host}"]\n'
                'state = "var/lib/cinch"\n'
                f'[host.alpha]\nroot = "{alpha_root}"\n'
                f'[host.beta]\nroot = "{beta_root}"\n'
            ),
        )
        failed = self.run_cinch(["-y"], use_root=False, check=False)
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(
            log.read_text().splitlines(),
            ["alpha:update:DRY=0:BATCH=1:MARKER=yes:ARGC=1:ARGS=--fail-alpha"],
        )

        # [host.<name>].tasks without global tasks works for that host, fails cleanly if another target lacks one
        write_text(
            self.repo / "cinch.toml",
            (
                'hosts = ["alpha", "beta"]\n'
                'layers = ["common", "hosts/{host}"]\n'
                'state = "var/lib/cinch"\n'
                f'[host.alpha]\nroot = "{alpha_root}"\n'
                f'[host.beta]\nroot = "{beta_root}"\ntasks = ["runs"]\n'
            ),
        )
        partial = self.run_cinch([], use_root=False, check=False)
        self.assertNotEqual(partial.returncode, 0)
        self.assertIn("alpha", partial.stderr)
        only_beta = self.run_cinch(["-H", "beta"], use_root=False)
        self.assertEqual(len(only_beta.stdout.splitlines()), 2)

        # tasks supports rollback as well
        write_text(
            self.repo / "cinch.toml",
            (
                'hosts = ["alpha", "beta"]\n'
                'tasks = ["rollback"]\n'
                'layers = ["common", "hosts/{host}"]\n'
                'state = "var/lib/cinch"\n'
                f'[host.alpha]\nroot = "{alpha_root}"\n'
                f'[host.beta]\nroot = "{beta_root}"\n'
            ),
        )
        self.run_cinch(["-y"], use_root=False)
        self.assertEqual((alpha_root / "etc/marker").read_text(), "v1\n")
        self.assertEqual((beta_root / "etc/marker").read_text(), "v1\n")

    def test_toml_config_validation(self):
        """invalid cinch.toml syntax, unknown fields, and bad tasks entries fail at config parse time."""
        bad_configs = [
            "not valid toml ===\n",
            'unknown_key = "nope"\n',
            '[host.alpha]\nunknown_key = "nope"\n',
            'hosts = ["alpha"]\ndefault = ["push"]\n',
            'hosts = ["alpha"]\n[host.alpha]\ndefault = ["push"]\n',
            'hosts = ["alpha"]\ntasks = []\n',
            'hosts = ["alpha"]\ntasks = [""]\n',
            'hosts = ["alpha"]\ntasks = [[]]\n',
            'hosts = ["alpha"]\ntasks = ["bogus"]\n',
            'hosts = ["alpha"]\ntasks = ["push extra"]\n',
            'hosts = ["alpha"]\ntasks = ["run"]\n',
            'hosts = ["alpha"]\ntasks = ["run ../escape"]\n',
            'hosts = ["alpha"]\ntasks = [["run", "../escape"]]\n',
            'hosts = ["alpha"]\ntasks = ["runs extra"]\n',
            'hosts = ["alpha"]\ntasks = ["rollback r1 r2"]\n',
            'hosts = ["alpha"]\ntasks = [["rollback", ""]]\n',
            '[host."bad/host"]\ntasks = ["push"]\n',
            'env = ["1INVALID"]\n',
            'state = "../escape"\n',
        ]
        for body in bad_configs:
            with self.subTest(body=body.strip()):
                write_text(self.repo / "cinch.toml", body)
                res = self.run_cinch(["-n", "runs"], check=False)
                self.assertNotEqual(res.returncode, 0, f"expected failure for: {body}")

    def test_managed_file_rename_and_removal(self):
        """renaming or removing a cinch-created file cleans it up, prunes empty dirs, triggers hooks, and rolls back."""
        log = self.tmp / "rename.log"
        (self.root / "var/lib").mkdir(parents=True)
        (self.root / "etc").mkdir(mode=0o755)
        write_text(self.repo / "common/overlay/etc/old.cfg", "old-body\n")
        write_text(self.repo / "common/overlay/etc/nested/sub/only.cfg", "only\n")
        write_text(self.repo / "common/overlay/etc/keepdir/gone.cfg", "gone\n")
        write_text(
            self.repo / "common/toolbox/on-cfg",
            f"#!/bin/sh\nprintf 'DRY=%s CHANGED=%s\\n' \"$CINCH_DRYRUN\" \"$(printf '%s' \"$CHANGED\" | tr '\\n' ',')\" >> '{log}'\n",
            mode=0o755,
        )
        write_text(self.repo / "common/hooks", "etc/*.cfg on-cfg\n")

        self.run_cinch(["-y", "push"])
        self.assertEqual((self.root / "etc/old.cfg").read_text(), "old-body\n")
        self.assertEqual((self.root / "etc/nested/sub/only.cfg").read_text(), "only\n")
        # add an untracked file inside keepdir so pruning leaves keepdir alone
        write_text(self.root / "etc/keepdir/untracked", "stay\n")

        # rename old.cfg -> new.cfg and drop nested/sub/only.cfg + keepdir/gone.cfg
        (self.repo / "common/overlay/etc/old.cfg").unlink()
        write_text(self.repo / "common/overlay/etc/new.cfg", "new-body\n")
        (self.repo / "common/overlay/etc/nested/sub/only.cfg").unlink()
        (self.repo / "common/overlay/etc/nested/sub").rmdir()
        (self.repo / "common/overlay/etc/nested").rmdir()
        (self.repo / "common/overlay/etc/keepdir/gone.cfg").unlink()
        (self.repo / "common/overlay/etc/keepdir").rmdir()

        # dry-run preview shows removals and additions, runs dry-run hook, leaves root untouched
        log.unlink()
        before = snapshot_tree(self.root, ignore_prefix=STATE_REL)
        prev = self.run_cinch(["-n", "push"])
        self.assertEqual(before, snapshot_tree(self.root, ignore_prefix=STATE_REL))
        self.assertIn("would remove etc/old.cfg", prev.stdout)
        self.assertIn("-old-body", prev.stdout)
        self.assertIn("etc/new.cfg", prev.stdout)
        self.assertIn("+new-body", prev.stdout)
        self.assertIn("would remove etc/nested/sub/only.cfg", prev.stdout)
        hook_line = log.read_text().strip()
        self.assertIn("DRY=1", hook_line)
        self.assertIn("etc/old.cfg", hook_line)
        self.assertIn("etc/new.cfg", hook_line)

        # interactive push declined leaves root and cached stage untouched
        declined = self.run_cinch(["push"], stdin_text="n\n", check=False)
        self.assertNotEqual(declined.returncode, 0)
        self.assertEqual(before, snapshot_tree(self.root, ignore_prefix=STATE_REL))

        # live push removes old files, prunes empty created dirs, installs new.cfg, runs hook
        log.unlink()
        live = self.run_cinch(["-y", "push"])
        self.assertIn("removed etc/old.cfg", live.stdout)
        self.assertFalse((self.root / "etc/old.cfg").exists())
        self.assertEqual((self.root / "etc/new.cfg").read_text(), "new-body\n")
        self.assertFalse((self.root / "etc/nested/sub/only.cfg").exists())
        self.assertFalse((self.root / "etc/nested/sub").exists())
        self.assertFalse((self.root / "etc/nested").exists())
        self.assertTrue((self.root / "etc").is_dir())
        self.assertFalse((self.root / "etc/keepdir/gone.cfg").exists())
        self.assertEqual((self.root / "etc/keepdir/untracked").read_text(), "stay\n")
        live_hook = log.read_text().strip()
        self.assertIn("DRY=0", live_hook)
        self.assertIn("etc/old.cfg", live_hook)
        self.assertIn("etc/new.cfg", live_hook)

        # second push is a clean no-op
        runs_before = len(self.run_cinch(["runs"]).stdout.strip().splitlines())
        noop = self.run_cinch(["-y", "push"])
        self.assertEqual(noop.stdout.strip(), "")
        self.assertEqual(len(self.run_cinch(["runs"]).stdout.strip().splitlines()), runs_before)

        # rollback restores old files and pruned dirs, removes new.cfg, and runs hook
        log.unlink()
        self.run_cinch(["-y", "rollback"])
        self.assertEqual((self.root / "etc/old.cfg").read_text(), "old-body\n")
        self.assertEqual((self.root / "etc/nested/sub/only.cfg").read_text(), "only\n")
        self.assertEqual((self.root / "etc/keepdir/gone.cfg").read_text(), "gone\n")
        self.assertFalse((self.root / "etc/new.cfg").exists())
        self.assertIn("etc/old.cfg", log.read_text())
        self.assertIn("etc/new.cfg", log.read_text())

        # re-pushing after rollback cleanly re-applies the rename and removals
        self.run_cinch(["-y", "push"])
        self.assertFalse((self.root / "etc/old.cfg").exists())
        self.assertFalse((self.root / "etc/nested").exists())
        self.assertEqual((self.root / "etc/new.cfg").read_text(), "new-body\n")

    def test_unmanage_restores_pre_cinch_original(self):
        """dropping an overlay file that overwrote an existing host file restores the pre-cinch original."""
        log = self.tmp / "restore.log"
        (self.root / "var/lib").mkdir(parents=True)
        distro = self.root / "etc/distro.conf"
        write_text(distro, "orig\n", 0o644)
        os.chown(distro, self.other.pw_uid, self.other.pw_gid)
        priv = self.root / "etc/priv-distro.conf"
        write_text(priv, "priv-orig\n", 0o640)
        os.chown(priv, self.other.pw_uid, self.other.pw_gid)
        orig_link = self.root / "etc/orig.link"
        os.symlink("target-a", orig_link)

        write_text(self.repo / "common/overlay/etc/distro.conf", "v1\n")
        write_text(self.repo / "common/overlay/etc/priv-distro.conf", "priv-v1\n")
        write_text(self.repo / "common/overlay/etc/orig.link", "replaced\n")
        write_text(
            self.repo / "common/toolbox/on-restore",
            f"#!/bin/sh\nprintf 'DRY=%s CHANGED=%s\\n' \"$CINCH_DRYRUN\" \"$(printf '%s' \"$CHANGED\" | tr '\\n' ',')\" >> '{log}'\n",
            mode=0o755,
        )
        write_text(self.repo / "common/hooks", "etc/* on-restore\n")

        self.run_cinch(["-y", "push"])
        self.assertEqual(distro.read_text(), "v1\n")
        self.assertEqual(priv.read_text(), "priv-v1\n")
        self.assertFalse(orig_link.is_symlink())
        self.assertEqual(orig_link.read_text(), "replaced\n")

        # second update must not overwrite the saved pre-cinch baseline in orig/
        write_text(self.repo / "common/overlay/etc/distro.conf", "v2\n")
        self.run_cinch(["-y", "push"])
        self.assertEqual(distro.read_text(), "v2\n")
        self.assertEqual(
            (self.root / STATE_REL / "orig/files/etc/distro.conf").read_text(),
            "orig\n",
        )

        # remove all from overlay (leaving overlay completely empty)
        (self.repo / "common/overlay/etc/distro.conf").unlink()
        (self.repo / "common/overlay/etc/priv-distro.conf").unlink()
        (self.repo / "common/overlay/etc/orig.link").unlink()
        (self.repo / "common/overlay/etc").rmdir()
        (self.repo / "common/overlay").rmdir()

        # dry run shows restore and diff without mutating root, including 0640 files
        log.unlink()
        before = snapshot_tree(self.root, ignore_prefix=STATE_REL)
        prev = self.run_cinch(["-n", "push"])
        self.assertEqual(before, snapshot_tree(self.root, ignore_prefix=STATE_REL))
        self.assertIn("would restore etc/distro.conf", prev.stdout)
        self.assertIn("-v2", prev.stdout)
        self.assertIn("+orig", prev.stdout)
        self.assertIn("would restore etc/priv-distro.conf", prev.stdout)
        self.assertNotIn("diff skipped for private file", prev.stdout)
        self.assertIn("-priv-v1", prev.stdout)
        self.assertIn("+priv-orig", prev.stdout)
        self.assertIn("would restore etc/orig.link", prev.stdout)
        self.assertIn("DRY=1", log.read_text())
        self.assertIn("etc/distro.conf", log.read_text())

        # live push restores exact pre-cinch content, mode, owner, and symlink
        log.unlink()
        live = self.run_cinch(["-y", "push"])
        self.assertIn("restored etc/distro.conf", live.stdout)
        self.assertIn("restored etc/priv-distro.conf", live.stdout)
        self.assertIn("restored etc/orig.link", live.stdout)
        self.assertEqual(distro.read_text(), "orig\n")
        st = os.lstat(distro)
        self.assertEqual((st.st_uid, st.st_gid), (self.other.pw_uid, self.other.pw_gid))
        self.assertEqual(file_mode(distro), 0o644)
        self.assertEqual(priv.read_text(), "priv-orig\n")
        self.assertEqual(file_mode(priv), 0o640)
        self.assertTrue(orig_link.is_symlink())
        self.assertEqual(os.readlink(orig_link), "target-a")
        self.assertIn("DRY=0", log.read_text())
        self.assertIn("etc/distro.conf", log.read_text())

        # second push is a clean no-op
        noop = self.run_cinch(["-y", "push"])
        self.assertEqual(noop.stdout.strip(), "")

        # rollback puts v2 and replaced back, and a subsequent push restores originals again
        self.run_cinch(["-y", "rollback"])
        self.assertEqual(distro.read_text(), "v2\n")
        self.assertEqual(priv.read_text(), "priv-v1\n")
        self.assertFalse(orig_link.is_symlink())
        self.assertEqual(orig_link.read_text(), "replaced\n")

        self.run_cinch(["-y", "push"])
        self.assertEqual(distro.read_text(), "orig\n")
        self.assertEqual(file_mode(distro), 0o644)
        self.assertEqual(file_mode(priv), 0o640)
        self.assertTrue(orig_link.is_symlink())
        self.assertEqual(os.readlink(orig_link), "target-a")

    def test_diverted_files_layer_precedence_and_undivert(self):
        """per-layer diverted removes host files, respects layer precedence, rolls back, and restores on un-divert."""
        log = self.tmp / "divert.log"
        (self.root / "var/lib").mkdir(parents=True)
        write_text(self.root / "etc/unwanted.conf", "distro-default\n", 0o644)
        write_text(self.root / "etc/reclaimed.conf", "orig2\n", 0o644)
        write_text(self.root / "etc/override-divert.conf", "orig3\n", 0o644)

        write_text(
            self.repo / "common/diverted",
            (
                "# files to divert\n"
                "\n"
                "etc/unwanted.conf\n"
                "etc/reclaimed.conf\n"
                "etc/already-gone.conf\n"
            ),
        )
        write_text(self.repo / "common/overlay/etc/override-divert.conf", "common-val\n")
        # later layer overlay beats earlier layer diverted; later layer diverted beats earlier layer overlay
        write_text(self.repo / "hosts/alpha/overlay/etc/reclaimed.conf", "host-wins\n")
        write_text(self.repo / "hosts/alpha/diverted", "etc/override-divert.conf\n")
        write_text(
            self.repo / "common/toolbox/on-divert",
            f"#!/bin/sh\nprintf 'DRY=%s CHANGED=%s\\n' \"$CINCH_DRYRUN\" \"$(printf '%s' \"$CHANGED\" | tr '\\n' ',')\" >> '{log}'\n",
            mode=0o755,
        )
        write_text(self.repo / "common/hooks", "etc/*.conf on-divert\n")

        # dry-run preview
        before = snapshot_tree(self.root, ignore_prefix=STATE_REL)
        prev = self.run_cinch(["-n", "push"])
        self.assertEqual(before, snapshot_tree(self.root, ignore_prefix=STATE_REL))
        self.assertIn("would divert etc/unwanted.conf", prev.stdout)
        self.assertIn("-distro-default", prev.stdout)
        self.assertIn("would divert etc/override-divert.conf", prev.stdout)
        self.assertNotIn("already-gone.conf", prev.stdout)
        self.assertIn("etc/reclaimed.conf", prev.stdout)
        self.assertIn("+host-wins", prev.stdout)
        self.assertIn("etc/unwanted.conf", log.read_text())

        # live push diverts unwanted + override-divert, installs reclaimed
        log.unlink()
        live = self.run_cinch(["-y", "push"])
        self.assertIn("diverted etc/unwanted.conf", live.stdout)
        self.assertIn("diverted etc/override-divert.conf", live.stdout)
        self.assertFalse((self.root / "etc/unwanted.conf").exists())
        self.assertFalse((self.root / "etc/override-divert.conf").exists())
        self.assertEqual((self.root / "etc/reclaimed.conf").read_text(), "host-wins\n")
        self.assertEqual(
            (self.root / STATE_REL / "orig/files/etc/unwanted.conf").read_text(),
            "distro-default\n",
        )
        self.assertIn("DRY=0", log.read_text())
        self.assertIn("etc/unwanted.conf", log.read_text())

        # idempotent second push
        noop = self.run_cinch(["-y", "push"])
        self.assertEqual(noop.stdout.strip(), "")

        # rollback restores diverted and replaced files
        self.run_cinch(["-y", "rollback"])
        self.assertEqual((self.root / "etc/unwanted.conf").read_text(), "distro-default\n")
        self.assertEqual((self.root / "etc/override-divert.conf").read_text(), "orig3\n")
        self.assertEqual((self.root / "etc/reclaimed.conf").read_text(), "orig2\n")

        # re-push diverts again
        self.run_cinch(["-y", "push"])
        self.assertFalse((self.root / "etc/unwanted.conf").exists())
        self.assertFalse((self.root / "etc/override-divert.conf").exists())

        # un-divert etc/unwanted.conf -> next push restores the original file from orig/
        write_text(
            self.repo / "common/diverted",
            "etc/reclaimed.conf\netc/already-gone.conf\n",
        )
        undiv_prev = self.run_cinch(["-n", "push"])
        self.assertIn("would restore etc/unwanted.conf", undiv_prev.stdout)
        self.assertIn("+distro-default", undiv_prev.stdout)
        self.assertFalse((self.root / "etc/unwanted.conf").exists())

        undiv = self.run_cinch(["-y", "push"])
        self.assertIn("restored etc/unwanted.conf", undiv.stdout)
        self.assertEqual((self.root / "etc/unwanted.conf").read_text(), "distro-default\n")

        # rollback of un-divert removes etc/unwanted.conf again, and re-push restores it again
        self.run_cinch(["-y", "rollback"])
        self.assertFalse((self.root / "etc/unwanted.conf").exists())
        self.run_cinch(["-y", "push"])
        self.assertEqual((self.root / "etc/unwanted.conf").read_text(), "distro-default\n")

    def test_diverted_private_diffs_validation_and_busybox(self):
        """private diffs are shown on divert/restore, bad diverted paths fail, and busybox sh works."""
        (self.root / "var/lib").mkdir(parents=True)
        write_text(self.root / "etc/secret.key", "SUPER_SECRET\n", 0o600)
        write_text(self.repo / "common/diverted", "etc/secret.key\n")

        prev = self.run_cinch(["-n", "push"])
        self.assertIn("would divert etc/secret.key", prev.stdout)
        self.assertNotIn("diff skipped for private file", prev.stdout)
        self.assertIn("-SUPER_SECRET", prev.stdout)

        self.run_cinch(["-y", "push"])
        self.assertFalse((self.root / "etc/secret.key").exists())

        # un-divert preview shows diff for private original file too
        write_text(self.repo / "common/diverted", "")
        restore_prev = self.run_cinch(["-n", "push"])
        self.assertIn("would restore etc/secret.key", restore_prev.stdout)
        self.assertNotIn("diff skipped for private file", restore_prev.stdout)
        self.assertIn("+SUPER_SECRET", restore_prev.stdout)

        self.run_cinch(["-y", "push"])
        self.assertEqual((self.root / "etc/secret.key").read_text(), "SUPER_SECRET\n")
        self.assertEqual(file_mode(self.root / "etc/secret.key"), 0o600)

        # invalid diverted paths and same-layer conflict fail at stage time
        for bad in ("/etc/abs\n", "../escape\n", "etc//double\n", "etc/trail/\n", "etc/./dot\n"):
            with self.subTest(bad=bad.strip()):
                write_text(self.repo / "common/diverted", bad)
                res = self.run_cinch(["-n", "push"], check=False)
                self.assertNotEqual(res.returncode, 0, f"expected failure for {bad!r}")

        write_text(self.repo / "common/overlay/etc/both.conf", "x\n")
        write_text(self.repo / "common/diverted", "etc/both.conf\n")
        same_layer = self.run_cinch(["-n", "push"], check=False)
        self.assertNotEqual(same_layer.returncode, 0)
        (self.repo / "common/overlay/etc/both.conf").unlink()

        # diverting an existing directory on host is refused safely
        (self.root / "etc/realdir").mkdir(parents=True)
        write_text(self.root / "etc/realdir/keep", "safe\n")
        write_text(self.repo / "common/diverted", "etc/realdir\n")
        dir_div = self.run_cinch(["-y", "push"], check=False)
        self.assertNotEqual(dir_div.returncode, 0)
        self.assertEqual((self.root / "etc/realdir/keep").read_text(), "safe\n")
        write_text(self.repo / "common/diverted", "")

        # verify divert + rename + restore under busybox sh when installed
        busybox = shutil.which("busybox")
        if busybox:
            sh_dir = self.tmp / "bb-div-bin"
            sh_dir.mkdir()
            os.symlink(busybox, sh_dir / "sh")
            bb_env = {"PATH": f"{sh_dir}:{os.environ['PATH']}"}
            write_text(self.root / "etc/bb-div.conf", "bb-orig\n", 0o644)
            write_text(self.repo / "common/diverted", "etc/bb-div.conf\n")
            write_text(self.repo / "common/overlay/etc/bb-a.conf", "a\n")
            self.run_cinch(["-y", "push"], extra_env=bb_env)
            self.assertFalse((self.root / "etc/bb-div.conf").exists())
            self.assertEqual((self.root / "etc/bb-a.conf").read_text(), "a\n")

            (self.repo / "common/overlay/etc/bb-a.conf").unlink()
            write_text(self.repo / "common/overlay/etc/bb-b.conf", "b\n")
            write_text(self.repo / "common/diverted", "")
            self.run_cinch(["-y", "push"], extra_env=bb_env)
            self.assertFalse((self.root / "etc/bb-a.conf").exists())
            self.assertEqual((self.root / "etc/bb-b.conf").read_text(), "b\n")
            self.assertEqual((self.root / "etc/bb-div.conf").read_text(), "bb-orig\n")

    def test_tasks_operations_single_stage_sync_and_ssh(self):
        """multi-op tasks stages once, syncs once, and chains all host commands in a single ssh call."""
        ssh_log = self.tmp / "ssh-calls.log"
        ev_log = self.tmp / "batch-events.log"
        counting_ssh = self.tmp / "ssh-count"
        write_text(
            counting_ssh,
            f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{ssh_log}'\nshift\nexec sh -c \"$*\"\n",
            mode=0o755,
        )

        write_text(self.repo / "common/overlay/etc/marker", "v1\n")
        write_text(
            self.repo / "common/toolbox/on-marker",
            f"#!/bin/sh\nprintf 'push:%s\\n' \"$CHANGED\" >> '{ev_log}'\n",
            mode=0o755,
        )
        write_text(self.repo / "common/hooks", "etc/marker on-marker\n")
        write_text(
            self.repo / "common/toolbox/update",
            f"#!/bin/sh\nprintf 'update:BATCH=%s\\n' \"$CINCH_BATCH\" >> '{ev_log}'\n",
            mode=0o755,
        )
        write_text(
            self.repo / "common/toolbox/health",
            f"#!/bin/sh\nprintf 'health:ARGS=%s\\n' \"$*\" >> '{ev_log}'\n",
            mode=0o755,
        )
        write_text(
            self.repo / "cinch.toml",
            (
                'hosts = ["alpha"]\n'
                'tasks = ["push", "run update", "run health --quick"]\n'
                'layers = ["common", "hosts/{host}"]\n'
                'state = "var/lib/cinch"\n'
            ),
        )

        res = self.run_cinch(["-y"], extra_env={"CINCH_SSH": str(counting_ssh)})
        self.assertEqual(res.stderr.count("cinch: alpha: staging"), 1, res.stderr)
        self.assertEqual(res.stderr.count("cinch: alpha: syncing"), 1, res.stderr)
        self.assertIn("cinch: alpha: pushing", res.stderr)
        self.assertIn("cinch: alpha: running update", res.stderr)
        self.assertIn("cinch: alpha: running health", res.stderr)
        # 2 ssh calls total: 1 for rsync, 1 compound ssh for push + update + health
        ssh_calls = ssh_log.read_text().splitlines()
        self.assertEqual(len(ssh_calls), 2, ssh_calls)
        self.assertEqual(
            ev_log.read_text().splitlines(),
            ["push:etc/marker", "update:BATCH=1", "health:ARGS=--quick"],
        )

        # non-staging tasks (runs + rollback) uses 1 ssh call total and 0 stages/syncs
        ssh_log.unlink()
        write_text(
            self.repo / "cinch.toml",
            (
                'hosts = ["alpha"]\n'
                'tasks = ["runs", "rollback"]\n'
                'layers = ["common", "hosts/{host}"]\n'
                'state = "var/lib/cinch"\n'
            ),
        )
        res2 = self.run_cinch(["-y"], extra_env={"CINCH_SSH": str(counting_ssh)})
        self.assertNotIn("staging", res2.stderr)
        self.assertNotIn("syncing", res2.stderr)
        self.assertEqual(len(ssh_log.read_text().splitlines()), 1)
        self.assertFalse((self.root / "etc/marker").exists())

    def test_ignore_patterns_and_host_override(self):
        """ignore patterns skip matching overlay/toolbox/depends entries, support negation and overrides, and trigger cleanup."""
        write_text(self.repo / "common/overlay/etc/app.conf", "ok\n")
        write_text(self.repo / "common/overlay/etc/.app.conf.swp", "swap\n")
        write_text(self.repo / "common/overlay/etc/app.conf~", "tilde\n")
        write_text(self.repo / "common/overlay/etc/drop.bak", "drop\n")
        write_text(self.repo / "common/overlay/etc/keep.bak", "keep\n")
        write_text(self.repo / "common/overlay/var/other.bak", "var\n")
        write_text(self.repo / "common/overlay/srv/__pycache__/mod.pyc", "pyc\n")
        write_text(self.repo / "common/overlay/srv/filedir/__pycache__", "file-not-dir\n")
        write_text(self.repo / "common/toolbox/hello", "#!/bin/sh\necho hi\n", mode=0o755)
        write_text(self.repo / "common/toolbox/.hello.swp", "swap\n")
        write_text(self.repo / "common/depends/base", "curl\n")
        write_text(self.repo / "common/depends/.base.swp", "swap\n")

        # first push without ignore puts .app.conf.swp on host
        self.run_cinch(["-y", "push"])
        self.assertTrue((self.root / "etc/.app.conf.swp").exists())

        # configure ignore in cinch.toml and per-host override for beta
        write_text(
            self.repo / "cinch.toml",
            (
                'hosts = ["alpha"]\n'
                'layers = ["common", "hosts/{host}"]\n'
                'state = "var/lib/cinch"\n'
                'ignore = ["*.swp", "*~", "__pycache__/", "etc/*.bak", "!etc/keep.bak"]\n'
                "\n"
                "[host.beta]\n"
                "ignore = []\n"
            ),
        )

        # pushing again cleans up previously pushed .app.conf.swp even while it remains in overlay/
        self.run_cinch(["-y", "push"])
        self.assertTrue((self.root / "etc/app.conf").exists())
        self.assertFalse((self.root / "etc/.app.conf.swp").exists())
        self.assertFalse((self.root / "etc/app.conf~").exists())
        self.assertFalse((self.root / "etc/drop.bak").exists())
        self.assertTrue((self.root / "etc/keep.bak").exists())
        self.assertTrue((self.root / "var/other.bak").exists())
        self.assertFalse((self.root / "srv/__pycache__").exists())
        self.assertTrue((self.root / "srv/filedir/__pycache__").exists())

        # toolbox/ and depends/ also honor ignore patterns
        stage_alpha = self.tmp / "stage-alpha"
        self.run_cinch(["stage", "alpha", str(stage_alpha)])
        self.assertTrue((stage_alpha / "toolbox/hello").exists())
        self.assertFalse((stage_alpha / "toolbox/.hello.swp").exists())
        self.assertTrue((stage_alpha / "depends/base").exists())
        self.assertFalse((stage_alpha / "depends/.base.swp").exists())

        # per-host override disables ignore for beta
        stage_beta = self.tmp / "stage-beta"
        self.run_cinch(["stage", "beta", str(stage_beta)])
        self.assertTrue((stage_beta / "files/etc/.app.conf.swp").exists())
        self.assertTrue((stage_beta / "files/srv/__pycache__/mod.pyc").exists())

        # invalid ignore patterns fail config validation
        for bad in ("", "   ", "../escape", "etc//double", "!", "/", "!/", "#comment"):
            with self.subTest(bad=bad):
                write_text(
                    self.repo / "cinch.toml",
                    f'hosts = ["alpha"]\nignore = ["{bad}"]\n',
                )
                res = self.run_cinch(["-n", "push"], check=False)
                self.assertNotEqual(res.returncode, 0, f"expected failure for {bad!r}")

    def test_gitignore_following_and_override(self):
        """gitignore = true follows repo and nested .gitignore rules, with per-host override and ignore refinement."""
        write_text(
            self.repo / ".gitignore",
            (
                "# editor swaps and caches\n"
                "\n"
                "*.swp\n"
                "*.swo\n"
                "__pycache__/\n"
                "hosts/alpha/overlay/var/www/html/\n"
                "**/temp.log\n"
                "*.bak\n"
                "!keep.bak\n"
            ),
        )
        write_text(self.repo / "hosts/alpha/overlay/etc/.gitignore", "*.local\n")
        write_text(self.repo / "hosts/alpha/overlay/etc/good.conf", "good\n")
        write_text(self.repo / "hosts/alpha/overlay/etc/.good.conf.swp", "swap\n")
        write_text(self.repo / "hosts/alpha/overlay/etc/skip.local", "local\n")
        write_text(self.repo / "hosts/alpha/overlay/srv/keep.local", "not-under-etc\n")
        write_text(self.repo / "hosts/alpha/overlay/var/www/html/index.html", "generated\n")
        write_text(self.repo / "hosts/alpha/overlay/var/log/sub/temp.log", "tmp\n")
        write_text(self.repo / "hosts/alpha/overlay/etc/drop.bak", "drop\n")
        write_text(self.repo / "hosts/alpha/overlay/etc/keep.bak", "keep\n")
        write_text(self.repo / "hosts/alpha/overlay/etc/override.bak", "override\n")
        write_text(self.repo / "common/toolbox/__pycache__/cache.pyc", "pyc\n")

        # default (gitignore omitted/false) stages gitignored files
        stage_default = self.tmp / "stage-default"
        self.run_cinch(["stage", "alpha", str(stage_default)])
        self.assertTrue((stage_default / "files/etc/.good.conf.swp").exists())
        self.assertTrue((stage_default / "files/var/www/html/index.html").exists())

        # enable gitignore = true plus a cinch.toml ignore negation, and disable for beta
        write_text(
            self.repo / "cinch.toml",
            (
                'hosts = ["alpha"]\n'
                'layers = ["common", "hosts/{host}"]\n'
                'state = "var/lib/cinch"\n'
                "gitignore = true\n"
                'ignore = ["!etc/override.bak"]\n'
                "\n"
                "[host.beta]\n"
                'layers = ["common", "hosts/alpha"]\n'
                "gitignore = false\n"
            ),
        )

        self.run_cinch(["-y", "push"])
        self.assertTrue((self.root / "etc/good.conf").exists())
        self.assertFalse((self.root / "etc/.good.conf.swp").exists())
        self.assertFalse((self.root / "etc/skip.local").exists())
        self.assertTrue((self.root / "srv/keep.local").exists())
        self.assertFalse((self.root / "var/www/html").exists())
        self.assertFalse((self.root / "var/log/sub/temp.log").exists())
        self.assertFalse((self.root / "etc/drop.bak").exists())
        self.assertTrue((self.root / "etc/keep.bak").exists())
        self.assertTrue((self.root / "etc/override.bak").exists())

        stage_alpha = self.tmp / "stage-gi-alpha"
        self.run_cinch(["stage", "alpha", str(stage_alpha)])
        self.assertFalse((stage_alpha / "toolbox/__pycache__").exists())

        # beta disables gitignore via per-host override
        stage_beta = self.tmp / "stage-gi-beta"
        self.run_cinch(["stage", "beta", str(stage_beta)])
        self.assertTrue((stage_beta / "files/etc/.good.conf.swp").exists())
        self.assertTrue((stage_beta / "files/var/www/html/index.html").exists())

    def test_blobs_sync_atomic_move_hooks_and_portability(self):
        """blobs sync via --compare-dest, move atomically without stage bloat, fire hooks, and honor --no-blobs."""
        blobs_src = self.tmp / "ext-blobs"
        blobs_src.mkdir()

        # executable binary (fixed file dest) and symlinked release tarball (dir dest)
        bin_v1 = blobs_src / "aimbot"
        bin_v1.write_bytes(b"\x7fELF\x00aimbot-v1\n")
        bin_v1.chmod(0o775)

        tb_v1 = blobs_src / "hmux-v1.tar.gz"
        tb_v1.write_bytes(b"\x1f\x8b\x08\x00tarball-v1\n")
        tb_v1.chmod(0o664)
        tb_v2 = blobs_src / "hmux-v2.tar.gz"
        tb_v2.write_bytes(b"\x1f\x8b\x08\x00tarball-v2\n")
        tb_v2.chmod(0o664)
        prod_link = blobs_src / "prod.tar.gz"
        prod_link.symlink_to(tb_v1.name)

        # earlier layer blob overridden by host layer
        override_v0 = blobs_src / "override-v0"
        override_v0.write_bytes(b"v0")
        override_v1 = blobs_src / "override-v1"
        override_v1.write_bytes(b"v1")

        # secret blob governed by perms rule
        priv_blob = blobs_src / "priv.bin"
        priv_blob.write_bytes(b"secret-blob-bytes")
        priv_blob.chmod(0o644)

        hook_log = self.tmp / "blob-hooks.log"
        write_text(
            self.repo / "common/blobs",
            f"{override_v0} usr/local/share/over.bin\n",
        )
        write_text(
            self.repo / "hosts/alpha/blobs",
            (
                "# local build artifacts\n"
                f"{bin_v1} usr/local/bin/aimbot\n"
                f"{prod_link} srv/hmux/images/\n"
                f"{override_v1} usr/local/share/over.bin\n"
                f"{priv_blob} etc/secret/priv.bin\n"
            ),
        )
        write_text(self.repo / "hosts/alpha/perms", "etc/secret root root 0600\n")
        write_text(
            self.repo / "hosts/alpha/hooks",
            (
                "srv/hmux/images/* on-hmux\n"
                "usr/local/bin/aimbot on-aimbot\n"
            ),
        )
        for tool in ("on-hmux", "on-aimbot"):
            write_text(
                self.repo / f"hosts/alpha/toolbox/{tool}",
                (
                    "#!/bin/sh\n"
                    f"printf '{tool} dry=%s changed=%s\\n' \"$CINCH_DRYRUN\" \"$CHANGED\" >> '{hook_log}'\n"
                ),
                mode=0o755,
            )
        write_text(
            self.repo / "hosts/alpha/toolbox/noop",
            "#!/bin/sh\nprintf 'noop ok\\n'\n",
            mode=0o755,
        )
        write_text(self.repo / "hosts/alpha/overlay/etc/app.conf", "v1\n")

        # dry run previews blobs without binary diff spam, runs hooks with DRYRUN=1, leaves root untouched
        dry = self.run_cinch(["-n", "push"])
        self.assertIn("cinch: alpha: staging blobs", dry.stderr)
        self.assertIn("cinch: alpha: staging blob usr/local/bin/aimbot (15 b)", dry.stderr)
        self.assertIn("cinch: alpha: staging blob srv/hmux/images/hmux-v1.tar.gz (15 b)", dry.stderr)
        self.assertIn("cinch: alpha: syncing blobs", dry.stderr)
        self.assertIn("cinch: alpha: syncing blob usr/local/bin/aimbot (15 b)", dry.stderr)
        self.assertIn("cinch: alpha: syncing blob srv/hmux/images/hmux-v1.tar.gz (15 b)", dry.stderr)
        self.assertIn("cinch: alpha: syncing blob usr/local/share/over.bin (2 b)", dry.stderr)
        self.assertIn("cinch: alpha: syncing blob etc/secret/priv.bin (17 b)", dry.stderr)
        self.assertNotIn("cinch: alpha: installing blobs", dry.stderr)
        self.assertNotIn("cinch: alpha: installing blob ", dry.stderr)
        self.assertIn("blob usr/local/bin/aimbot", dry.stdout)
        self.assertIn("blob srv/hmux/images/hmux-v1.tar.gz", dry.stdout)
        self.assertNotIn("\x7fELF", dry.stdout)
        self.assertFalse((self.root / "usr/local/bin/aimbot").exists())
        self.assertFalse((self.root / "srv/hmux/images/hmux-v1.tar.gz").exists())
        dry_hooks = hook_log.read_text().splitlines()
        self.assertIn("on-hmux dry=1 changed=srv/hmux/images/hmux-v1.tar.gz", dry_hooks)
        self.assertIn("on-aimbot dry=1 changed=usr/local/bin/aimbot", dry_hooks)

        # live push installs normalized modes, perms, layer override, fires hooks, leaves 0 bytes in stage/preview/orig/backup
        hook_log.unlink()
        live = self.run_cinch(["-y", "push"])
        self.assertIn("cinch: alpha: staging blobs", live.stderr)
        self.assertIn("cinch: alpha: staging blob usr/local/bin/aimbot (15 b)", live.stderr)
        self.assertIn("cinch: alpha: syncing blobs", live.stderr)
        # blobs were already synced into preview/blobs during the preceding dry run
        self.assertNotIn("cinch: alpha: syncing blob ", live.stderr)
        self.assertIn("cinch: alpha: installing blobs", live.stderr)
        self.assertIn("cinch: alpha: installing blob usr/local/bin/aimbot", live.stderr)
        self.assertIn("cinch: alpha: installing blob srv/hmux/images/hmux-v1.tar.gz", live.stderr)
        self.assertIn("cinch: alpha: installing blob usr/local/share/over.bin", live.stderr)
        self.assertIn("cinch: alpha: installing blob etc/secret/priv.bin", live.stderr)
        aimbot_dst = self.root / "usr/local/bin/aimbot"
        hmux_dst = self.root / "srv/hmux/images/hmux-v1.tar.gz"
        over_dst = self.root / "usr/local/share/over.bin"
        priv_dst = self.root / "etc/secret/priv.bin"
        self.assertEqual(aimbot_dst.read_bytes(), b"\x7fELF\x00aimbot-v1\n")
        self.assertEqual(stat.S_IMODE(aimbot_dst.stat().st_mode), 0o755)
        self.assertEqual(hmux_dst.read_bytes(), b"\x1f\x8b\x08\x00tarball-v1\n")
        self.assertEqual(stat.S_IMODE(hmux_dst.stat().st_mode), 0o644)
        self.assertEqual(over_dst.read_bytes(), b"v1")
        self.assertEqual(stat.S_IMODE(priv_dst.stat().st_mode), 0o600)
        self.assertEqual(
            hook_log.read_text().splitlines(),
            [
                "on-hmux dry=0 changed=srv/hmux/images/hmux-v1.tar.gz",
                "on-aimbot dry=0 changed=usr/local/bin/aimbot",
            ],
        )
        # no lingering blobs in state/preview, state/stage, orig, or run backups
        state_dir = self.root / "var/lib/cinch"
        self.assertFalse((state_dir / "stage/blobs").exists())
        self.assertFalse((state_dir / "preview/blobs/usr/local/bin/aimbot").exists())
        self.assertFalse((state_dir / "orig/files/usr/local/bin/aimbot").exists())
        runs = sorted((state_dir / "runs").iterdir())
        self.assertEqual(len(runs), 1)
        self.assertFalse((runs[0] / "backup/usr/local/bin/aimbot").exists())

        # second push is idempotent: 0 bytes transferred into preview/blobs and no hooks run
        hook_log.unlink()
        again = self.run_cinch(["-y", "push"])
        self.assertEqual(again.stdout.strip(), "")
        self.assertNotIn("cinch: alpha: syncing blob ", again.stderr)
        self.assertNotIn("cinch: alpha: installing blobs", again.stderr)
        self.assertNotIn("cinch: alpha: installing blob ", again.stderr)
        self.assertFalse(hook_log.exists())
        self.assertFalse((state_dir / "preview/blobs/usr/local/bin/aimbot").exists())

        # repoint prod.tar.gz symlink to v2 and update aimbot binary: only those transfer and fire hooks
        prod_link.unlink()
        prod_link.symlink_to(tb_v2.name)
        bin_v1.write_bytes(b"\x7fELF\x00aimbot-v2-updated\n")
        updated = self.run_cinch(["-y", "push"])
        self.assertIn("cinch: alpha: syncing blob usr/local/bin/aimbot (23 b)", updated.stderr)
        self.assertIn("cinch: alpha: syncing blob srv/hmux/images/hmux-v2.tar.gz (15 b)", updated.stderr)
        self.assertNotIn("cinch: alpha: syncing blob usr/local/share/over.bin", updated.stderr)
        self.assertNotIn("cinch: alpha: syncing blob etc/secret/priv.bin", updated.stderr)
        self.assertIn("cinch: alpha: installing blob usr/local/bin/aimbot", updated.stderr)
        self.assertIn("cinch: alpha: installing blob srv/hmux/images/hmux-v2.tar.gz", updated.stderr)
        self.assertNotIn("cinch: alpha: installing blob usr/local/share/over.bin", updated.stderr)
        self.assertNotIn("cinch: alpha: installing blob etc/secret/priv.bin", updated.stderr)
        self.assertEqual(aimbot_dst.read_bytes(), b"\x7fELF\x00aimbot-v2-updated\n")
        self.assertTrue((self.root / "srv/hmux/images/hmux-v2.tar.gz").exists())
        # previous tarball stays on host (blobs are not manifest-pruned)
        self.assertTrue(hmux_dst.exists())
        self.assertEqual(
            hook_log.read_text().splitlines(),
            [
                "on-hmux dry=0 changed=srv/hmux/images/hmux-v2.tar.gz",
                "on-aimbot dry=0 changed=usr/local/bin/aimbot",
            ],
        )

        # rollback of a run that also changed an overlay file restores overlay but leaves blobs untouched
        write_text(self.repo / "hosts/alpha/overlay/etc/app.conf", "v2\n")
        bin_v1.write_bytes(b"\x7fELF\x00aimbot-v3\n")
        self.run_cinch(["-y", "push"])
        self.assertEqual((self.root / "etc/app.conf").read_text(), "v2\n")
        self.assertEqual(aimbot_dst.read_bytes(), b"\x7fELF\x00aimbot-v3\n")
        self.run_cinch(["-y", "rollback"])
        self.assertEqual((self.root / "etc/app.conf").read_text(), "v1\n")
        self.assertEqual(aimbot_dst.read_bytes(), b"\x7fELF\x00aimbot-v3\n")

        # missing blob source fails push by default, but succeeds with --no-blobs and with cinch run
        bin_v1.unlink()
        missing = self.run_cinch(["-n", "push"], check=False)
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("aimbot", missing.stderr)

        write_text(self.repo / "hosts/alpha/overlay/etc/app.conf", "v3\n")
        self.run_cinch(["-y", "--no-blobs", "push"])
        self.assertEqual((self.root / "etc/app.conf").read_text(), "v3\n")

        run_out = self.run_cinch(["run", "noop"])
        self.assertIn("noop ok", run_out.stdout)

        # blob path conflicting with overlay fails staging
        write_text(self.repo / "hosts/alpha/blobs", f"{override_v1} etc/app.conf\n")
        conflict = self.run_cinch(["-n", "push"], check=False)
        self.assertNotEqual(conflict.returncode, 0)
        self.assertIn("conflict", conflict.stderr.lower())

    def test_blobs_progress_local_transport_and_sizes(self):
        """local transport reports per-blob staging, syncing, and installing progress with human sizes."""
        local_host = socket.gethostname().split(".")[0]
        blobs_src = self.tmp / "local-blobs"
        blobs_src.mkdir()
        payload = blobs_src / "model.bin"
        payload.write_bytes(b"x" * 2048)
        write_text(
            self.repo / f"hosts/{local_host}/blobs",
            f"{payload} usr/local/share/model.bin\n",
        )

        first = self.run_cinch(
            ["-y", "-H", local_host, "push"],
            extra_env={"CINCH_SSH": "/nonexistent-ssh-binary"},
        )
        self.assertIn(f"cinch: {local_host}: staging blob usr/local/share/model.bin (2.0 kib)", first.stderr)
        self.assertIn(f"cinch: {local_host}: syncing blob usr/local/share/model.bin (2.0 kib)", first.stderr)
        self.assertIn(f"cinch: {local_host}: installing blob usr/local/share/model.bin", first.stderr)
        self.assertEqual((self.root / "usr/local/share/model.bin").read_bytes(), b"x" * 2048)

        second = self.run_cinch(
            ["-y", "-H", local_host, "push"],
            extra_env={"CINCH_SSH": "/nonexistent-ssh-binary"},
        )
        self.assertNotIn(f"cinch: {local_host}: syncing blob ", second.stderr)
        self.assertNotIn(f"cinch: {local_host}: installing blob ", second.stderr)

    def test_verbose_flag_streams_rsync_progress_and_env(self):
        """-v/--verbose and CINCH_VERBOSE=1 stream rsync -v --progress and pass CINCH_VERBOSE to hooks/tools."""
        blobs_src = self.tmp / "verbose-blobs"
        blobs_src.mkdir()
        blob = blobs_src / "v.bin"
        blob.write_bytes(b"v" * 2048)

        hook_log = self.tmp / "verbose-hook.log"
        write_text(self.repo / "common/overlay/etc/v.conf", "v1\n")
        write_text(
            self.repo / "hosts/alpha/blobs",
            f"{blob} usr/local/share/v.bin\n",
        )
        write_text(self.repo / "hosts/alpha/hooks", "etc/v.conf on-v\n")
        write_text(
            self.repo / "hosts/alpha/toolbox/on-v",
            f"#!/bin/sh\nprintf 'VERBOSE=%s\\n' \"$CINCH_VERBOSE\" >> '{hook_log}'\n",
            mode=0o755,
        )
        write_text(
            self.repo / "hosts/alpha/toolbox/check-v",
            "#!/bin/sh\nprintf 'TOOL_VERBOSE=%s\\n' \"$CINCH_VERBOSE\"\n",
            mode=0o755,
        )

        # verbose push streams rsync -v --progress directly, prints layers, and sets CINCH_VERBOSE=1
        verb = self.run_cinch(["-v", "-y", "push"])
        self.assertIn("cinch: alpha: staging layer common", verb.stderr)
        self.assertIn("cinch: alpha: staging layer hosts/alpha", verb.stderr)
        self.assertIn("sending incremental file list", verb.stdout)
        self.assertIn("blobs/usr/local/share/v.bin", verb.stdout)
        self.assertIn("100%", verb.stdout)
        self.assertIn("sent ", verb.stdout)
        self.assertEqual(hook_log.read_text().splitlines(), ["VERBOSE=1"])

        # default non-verbose push suppresses rsync progress and sets CINCH_VERBOSE=0
        hook_log.unlink()
        write_text(self.repo / "common/overlay/etc/v.conf", "v2\n")
        quiet = self.run_cinch(["-y", "push"])
        self.assertNotIn("sending incremental file list", quiet.stdout)
        self.assertNotIn("100%", quiet.stdout)
        self.assertEqual(hook_log.read_text().splitlines(), ["VERBOSE=0"])

        # verbose rollback restores cleanly and streams rsync progress
        rb = self.run_cinch(["--verbose", "-y", "rollback"])
        self.assertIn("100%", rb.stdout)
        self.assertEqual((self.root / "etc/v.conf").read_text(), "v1\n")

        # CINCH_VERBOSE=1 env var matches -v for cinch run
        tool_quiet = self.run_cinch(["run", "check-v"])
        self.assertIn("TOOL_VERBOSE=0", tool_quiet.stdout)
        tool_verb = self.run_cinch(["run", "check-v"], extra_env={"CINCH_VERBOSE": "1"})
        self.assertIn("TOOL_VERBOSE=1", tool_verb.stdout)
        self.assertIn("sending incremental file list", tool_verb.stdout)

        # local transport also streams rsync -v --progress
        local_host = socket.gethostname().split(".")[0]
        write_text(self.repo / f"hosts/{local_host}/overlay/etc/local-v.conf", "lv\n")
        loc = self.run_cinch(
            ["-v", "-y", "-H", local_host, "push"],
            extra_env={"CINCH_SSH": "/nonexistent-ssh-binary"},
        )
        self.assertIn("sending incremental file list", loc.stdout)
        self.assertIn("100%", loc.stdout)
        self.assertEqual((self.root / "etc/local-v.conf").read_text(), "lv\n")

    def test_force_flag_exports_cinch_force_env(self):
        """-f/--force and CINCH_FORCE=1 propagate CINCH_FORCE=1 to hooks and tools (default 0)."""
        hook_log = self.tmp / "force-hook.log"
        write_text(self.repo / "common/overlay/etc/f.conf", "f1\n")
        write_text(self.repo / "common/hooks", "etc/f.conf check-f-hook\n")
        write_text(
            self.repo / "common/toolbox/check-f-hook",
            f"#!/bin/sh\nprintf 'HOOK_FORCE=%s\\n' \"$CINCH_FORCE\" >> '{hook_log}'\n",
            mode=0o755,
        )
        write_text(
            self.repo / "hosts/alpha/toolbox/check-f-tool",
            "#!/bin/sh\nprintf 'TOOL_FORCE=%s\\n' \"$CINCH_FORCE\"\n",
            mode=0o755,
        )

        # default push exports CINCH_FORCE=0
        self.run_cinch(["-y", "push"])
        self.assertEqual(hook_log.read_text().splitlines(), ["HOOK_FORCE=0"])

        # -f push exports CINCH_FORCE=1 to hooks
        hook_log.unlink()
        write_text(self.repo / "common/overlay/etc/f.conf", "f2\n")
        self.run_cinch(["-f", "-y", "push"])
        self.assertEqual(hook_log.read_text().splitlines(), ["HOOK_FORCE=1"])

        # --force rollback exports CINCH_FORCE=1 to hooks
        hook_log.unlink()
        self.run_cinch(["--force", "-y", "rollback"])
        self.assertEqual(hook_log.read_text().splitlines(), ["HOOK_FORCE=1"])

        # cinch run respects default (0), -f (1), and CINCH_FORCE=1 env var
        self.assertIn("TOOL_FORCE=0", self.run_cinch(["run", "check-f-tool"]).stdout)
        self.assertIn("TOOL_FORCE=1", self.run_cinch(["-f", "run", "check-f-tool"]).stdout)
        self.assertIn(
            "TOOL_FORCE=1",
            self.run_cinch(["run", "check-f-tool"], extra_env={"CINCH_FORCE": "1"}).stdout,
        )

    def test_keep_going_continues_across_operations_and_hosts(self):
        log = self.tmp / "keep-going.log"
        write_text(
            self.repo / "cinch.toml",
            'hosts = ["alpha", "beta"]\n'
            'tasks = ["run ok1", "run boom", "run ok2"]\n'
            'layers = ["common", "hosts/{host}"]\n',
        )
        for name in ("ok1", "ok2"):
            write_text(
                self.repo / f"common/toolbox/{name}",
                f"#!/bin/sh\nprintf '%s:{name}\\n' \"$HOST\" >> '{log}'\n",
                mode=0o755,
            )
        write_text(
            self.repo / "common/toolbox/boom",
            f"#!/bin/sh\nprintf '%s:boom\\n' \"$HOST\" >> '{log}'\n"
            '[ "$HOST" = "alpha" ] && exit 1\n'
            "exit 0\n",
            mode=0o755,
        )
        write_text(
            self.repo / "common/toolbox/echo-args",
            "#!/bin/sh\nprintf 'args:%s\\n' \"$*\"\n",
            mode=0o755,
        )

        # strict default stops at first failing step on first failing host
        strict = self.run_cinch(["-y"], check=False)
        self.assertNotEqual(strict.returncode, 0)
        self.assertEqual(log.read_text().splitlines(), ["alpha:ok1", "alpha:boom"])

        # -k runs remaining steps on alpha AND continues to beta, exiting non-zero
        log.unlink()
        kept = self.run_cinch(["-y", "-k"], check=False)
        self.assertNotEqual(kept.returncode, 0)
        self.assertIn("failed on host(s): alpha", kept.stderr)
        self.assertEqual(
            log.read_text().splitlines(),
            [
                "alpha:ok1",
                "alpha:boom",
                "alpha:ok2",
                "beta:ok1",
                "beta:boom",
                "beta:ok2",
            ],
        )

        # CINCH_KEEP_GOING=1 works across hosts for `cinch run` too
        log.unlink()
        env_kept = self.run_cinch(
            ["-y", "run", "boom"],
            extra_env={"CINCH_KEEP_GOING": "1"},
            check=False,
        )
        self.assertNotEqual(env_kept.returncode, 0)
        self.assertIn("failed on host(s): alpha", env_kept.stderr)
        self.assertEqual(log.read_text().splitlines(), ["alpha:boom", "beta:boom"])

        # --keep-going exits 0 when every targeted host succeeds
        log.unlink()
        ok = self.run_cinch(["-y", "--keep-going", "-H", "beta"])
        self.assertEqual(ok.returncode, 0)
        self.assertEqual(
            log.read_text().splitlines(),
            ["beta:ok1", "beta:boom", "beta:ok2"],
        )

        # tool-level --keep-going / -k after `run <tool>` passes through to the tool
        pass_through = self.run_cinch(["-H", "alpha", "run", "echo-args", "--keep-going", "-k"])
        self.assertIn("args:--keep-going -k", pass_through.stdout)

    def test_hosts_and_shell_subcommands(self):
        local = socket.gethostname().split(".", 1)[0]
        ssh_log = self.tmp / "shell-ssh.log"
        fake_ssh = self.tmp / "shell-fake-ssh"
        write_text(
            fake_ssh,
            f"#!/bin/sh\nprintf 'ARG:%s\\n' \"$@\" > '{ssh_log}'\n",
            mode=0o755,
        )
        local_marker = self.tmp / "local-shell.log"
        local_bin = self.tmp / "local-shell-cmd"
        write_text(
            local_bin,
            f"#!/bin/sh\nprintf 'LOCAL:%s\\n' \"$*\" > '{local_marker}'\n",
            mode=0o755,
        )

        write_text(
            self.repo / "cinch.toml",
            f'hosts = ["{local}", "alpha", "router"]\n'
            'layers = ["common", "hosts/{host}"]\n'
            'shell = ["screen", "-x", "-R", "-S", "control"]\n'
            "\n"
            "[host.router]\n"
            "shell = []\n"
            "\n"
            "[host.custom]\n"
            'shell = "tmux attach -t main"\n'
            "\n"
            f"[host.{local}]\n"
            f'shell = ["{local_bin}", "-x", "control"]\n',
        )

        # cinch hosts prints resolved hosts one per line and honors -H
        all_hosts = self.run_cinch(["hosts"])
        self.assertEqual(all_hosts.stdout.splitlines(), [local, "alpha", "router"])
        subset = self.run_cinch(["-H", "alpha,custom", "hosts"])
        self.assertEqual(subset.stdout.splitlines(), ["alpha", "custom"])

        # remote shell runs configured command via CINCH_SSH
        self.run_cinch(["shell", "alpha"], extra_env={"CINCH_SSH": str(fake_ssh)})
        self.assertEqual(
            ssh_log.read_text().splitlines(),
            ["ARG:alpha", "ARG:'screen' '-x' '-R' '-S' 'control'"],
        )

        # per-host shell = [] clears global shell to a plain login shell
        ssh_log.unlink()
        self.run_cinch(["shell", "router"], extra_env={"CINCH_SSH": str(fake_ssh)})
        self.assertEqual(ssh_log.read_text().splitlines(), ["ARG:router"])

        # string shell config splits into argv
        ssh_log.unlink()
        self.run_cinch(["-H", "custom", "shell"], extra_env={"CINCH_SSH": str(fake_ssh)})
        self.assertEqual(
            ssh_log.read_text().splitlines(),
            ["ARG:custom", "ARG:'tmux' 'attach' '-t' 'main'"],
        )

        # trailing -- cmd overrides configured shell for a one-off command
        ssh_log.unlink()
        self.run_cinch(
            ["shell", "alpha", "--", "htop", "-d", "10"],
            extra_env={"CINCH_SSH": str(fake_ssh)},
        )
        self.assertEqual(
            ssh_log.read_text().splitlines(),
            ["ARG:alpha", "ARG:'htop' '-d' '10'"],
        )

        # no host arg defaults to local host and runs locally without ssh
        self.run_cinch(["shell"], extra_env={"CINCH_SSH": str(fake_ssh)})
        self.assertEqual(local_marker.read_text().strip(), "LOCAL:-x control")

        # -n dry-run prints the command without running it (using default ssh when CINCH_SSH unset)
        ssh_log.unlink()
        dry = self.run_cinch(["-n", "shell", "alpha"], extra_env={"CINCH_SSH": ""})
        self.assertIn("ssh -t alpha -- 'screen' '-x' '-R' '-S' 'control'", dry.stdout)
        self.assertFalse(ssh_log.exists())

        # errors on multiple hosts or specifying both positional host and -H
        multi = self.run_cinch(["-H", "alpha,router", "shell"], check=False)
        self.assertNotEqual(multi.returncode, 0)
        both = self.run_cinch(["-H", "alpha", "shell", "router"], check=False)
        self.assertNotEqual(both.returncode, 0)

    def test_lock_pid_signal_cleanup_and_batch_pty(self):
        """lock reports holder pid, HUP/INT/TERM clean lock, and batch remote runs allocate ssh -t on a tty."""
        ready = self.tmp / "tool.ready"
        write_text(self.repo / "common/overlay/etc/a", "a\n")
        write_text(
            self.repo / "common/toolbox/wait-sig",
            f"#!/bin/sh\n: > '{ready}'\nexec sleep 30\n",
            mode=0o755,
        )
        # initial push stages cinch-host under $STATE/stage
        self.run_cinch(["-y", "push"])

        # lock with pid file reports holder pid in both send_stage and offline cinch-host
        lock_dir = self.root / STATE_REL / "lock"
        lock_dir.mkdir(parents=True)
        (lock_dir / "pid").write_text("424242\n")
        blocked = self.run_cinch(["-y", "push"], check=False)
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("pid 424242", blocked.stderr)

        host_script = self.root / STATE_REL / "stage/cinch-host"
        offline = subprocess.run(
            ["sh", str(host_script), "--root", str(self.root), "-y", "push"],
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertNotEqual(offline.returncode, 0)
        self.assertIn("pid 424242", offline.stderr)
        (lock_dir / "pid").unlink()
        lock_dir.rmdir()

        # SIGHUP, SIGINT, and SIGTERM sent to cinch-host's process group clean up the lock
        for sig, expected_rc in (
            (signal.SIGHUP, 129),
            (signal.SIGINT, 130),
            (signal.SIGTERM, 143),
        ):
            if ready.exists():
                ready.unlink()
            proc = subprocess.Popen(
                ["sh", str(host_script), "--root", str(self.root), "-y", "run", "wait-sig"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            deadline = time.monotonic() + 5.0
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(ready.exists(), f"wait-sig did not start before {sig.name}")
            self.assertTrue(lock_dir.is_dir(), f"lock missing while running before {sig.name}")
            os.killpg(proc.pid, sig)
            proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, expected_rc, f"wrong rc for {sig.name}")
            self.assertFalse(lock_dir.exists(), f"lock leaked after {sig.name}")

        # remote batch command allocates ssh -t when both stdin and stdout are a tty, not when piped
        fake_bin = self.tmp / "pty-bin"
        fake_bin.mkdir()
        ssh_args_log = self.tmp / "ssh-pty-args.log"
        fake_ssh = fake_bin / "ssh"
        fake_ssh.write_text(
            "#!/bin/sh\n"
            f"printf '%s\\n' \"$*\" >> '{ssh_args_log}'\n"
            "if [ \"${1:-}\" = '-t' ]; then shift; fi\n"
            "shift\n"
            "exec sh -c \"$*\"\n"
        )
        fake_ssh.chmod(0o755)

        env = os.environ.copy()
        env["XDG_CACHE_HOME"] = str(self.cache)
        env["PATH"] = f"{fake_bin}:{env['PATH']}"
        env.pop("CINCH_SSH", None)
        env.pop("CINCH_DRYRUN", None)
        env.pop("CINCH_BATCH", None)
        env.pop("CINCH_VERBOSE", None)

        master, slave = pty.openpty()
        try:
            proc = subprocess.Popen(
                [str(BIN_PATH), "-C", str(self.repo), "--root", str(self.root), "-y", "push"],
                env=env,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                close_fds=True,
            )
            os.close(slave)
            slave = -1
            # drain pty output so child never blocks
            while True:
                try:
                    chunk = os.read(master, 4096)
                    if not chunk:
                        break
                except OSError:
                    break
            proc.wait(timeout=10)
            self.assertEqual(proc.returncode, 0)
        finally:
            if slave >= 0:
                os.close(slave)
            os.close(master)

        ssh_calls = ssh_args_log.read_text().splitlines()
        self.assertTrue(
            any(line.startswith("-t alpha ") for line in ssh_calls),
            f"expected ssh -t for tty batch push, got: {ssh_calls}",
        )

        # piped stdout (non-tty) must not pass -t for batch runs
        ssh_args_log.unlink()
        piped = subprocess.run(
            [str(BIN_PATH), "-C", str(self.repo), "--root", str(self.root), "-y", "runs"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(piped.returncode, 0)
        piped_calls = ssh_args_log.read_text().splitlines()
        self.assertFalse(
            any(line.startswith("-t ") for line in piped_calls),
            f"unexpected ssh -t on piped stdout: {piped_calls}",
        )

    def test_quiet_mode_suppression_failure_dump_and_safety(self):
        """-q/--quiet suppresses child output on success, dumps failed step output, exports CINCH_QUIET, and guards interactivity."""
        log = self.tmp / "quiet-events.log"
        blob_src = self.tmp / "payload.bin"
        write_text(blob_src, "blob-bytes\n", 0o755)

        write_text(
            self.repo / "cinch.toml",
            (
                'hosts = ["alpha"]\n'
                'tasks = ["push", "run update", "run health"]\n'
                'layers = ["common", "hosts/{host}"]\n'
                'state = "var/lib/cinch"\n'
            ),
        )
        write_text(self.repo / "common/overlay/etc/app.conf", "v1\n")
        write_text(self.repo / "common/blobs", f"{blob_src} usr/local/bin/payload\n")
        write_text(
            self.repo / "common/toolbox/noisy-hook",
            (
                "#!/bin/sh\n"
                "set -eu\n"
                f"printf 'HOOK QUIET=%s DRY=%s\\n' \"$CINCH_QUIET\" \"$CINCH_DRYRUN\" >> '{log}'\n"
                "printf 'HOOK_STDOUT_NOISE\\n'\n"
                "printf 'HOOK_STDERR_NOISE\\n' >&2\n"
            ),
            mode=0o755,
        )
        write_text(self.repo / "common/hooks", "etc/app.conf noisy-hook\n")
        write_text(
            self.repo / "common/toolbox/update",
            (
                "#!/bin/sh\n"
                "set -eu\n"
                f"printf 'UPDATE QUIET=%s ARGS=%s\\n' \"$CINCH_QUIET\" \"$*\" >> '{log}'\n"
                "printf 'UPDATE_STDOUT_NOISE\\n'\n"
                "printf 'UPDATE_STDERR_NOISE\\n' >&2\n"
            ),
            mode=0o755,
        )
        write_text(
            self.repo / "common/toolbox/health",
            (
                "#!/bin/sh\n"
                "set -eu\n"
                f"printf 'HEALTH QUIET=%s\\n' \"$CINCH_QUIET\" >> '{log}'\n"
                "printf 'HEALTH_STDOUT_NOISE\\n'\n"
                "printf 'HEALTH_STDERR_NOISE\\n' >&2\n"
            ),
            mode=0o755,
        )
        write_text(
            self.repo / "common/toolbox/fail-step",
            (
                "#!/bin/sh\n"
                "set -eu\n"
                "printf 'FAIL_STEP_STDOUT\\n'\n"
                "printf 'FAIL_STEP_STDERR\\n' >&2\n"
                "exit 7\n"
            ),
            mode=0o755,
        )

        # 1. mutual exclusion with -v/--verbose (CLI flags and env vars)
        for bad_args, extra in (
            (["-q", "-v", "-y", "push"], None),
            (["--quiet", "--verbose", "-y", "push"], None),
            (["-q", "-y", "push"], {"CINCH_VERBOSE": "1"}),
            (["-v", "-y", "push"], {"CINCH_QUIET": "1"}),
            (["-y", "push"], {"CINCH_QUIET": "1", "CINCH_VERBOSE": "1"}),
        ):
            res = self.run_cinch(bad_args, extra_env=extra, check=False)
            self.assertNotEqual(res.returncode, 0, f"expected conflict for {bad_args} {extra}")

        # 2. interactive safety: -q without -y or -n fails fast on mutating/interactive ops
        for bad_cmd in (["-q", "push"], ["-q", "run", "health"], ["-q", "rollback"], ["-q", "shell"], ["-q"]):
            res = self.run_cinch(bad_cmd, check=False)
            self.assertNotEqual(res.returncode, 0, f"expected interactive guard for {bad_cmd}")
        self.assertFalse((self.root / "etc/app.conf").exists())
        self.assertFalse(log.exists())

        # 3. quiet dry-run (-q -n) succeeds without mutating root and suppresses diff/hook noise
        dry = self.run_cinch(["-q", "-n"])
        self.assertEqual(dry.stdout, "")
        self.assertNotIn("HOOK_STDOUT_NOISE", dry.stderr)
        self.assertNotIn("UPDATE_STDOUT_NOISE", dry.stderr)
        self.assertIn("cinch: alpha: staging", dry.stderr)
        self.assertIn("cinch: alpha: previewing", dry.stderr)
        self.assertIn("cinch: alpha: previewing update", dry.stderr)
        self.assertFalse((self.root / "etc/app.conf").exists())
        self.assertIn("HOOK QUIET=1 DRY=1", log.read_text())

        # 4. quiet batch run (-q -y) suppresses child stdout/stderr and per-blob lines, keeps step lines
        log.unlink()
        ok = self.run_cinch(["-q", "-y"])
        self.assertEqual(ok.stdout, "")
        for noise in (
            "HOOK_STDOUT_NOISE",
            "HOOK_STDERR_NOISE",
            "UPDATE_STDOUT_NOISE",
            "UPDATE_STDERR_NOISE",
            "HEALTH_STDOUT_NOISE",
            "HEALTH_STDERR_NOISE",
            "staging blob ",
            "syncing blob ",
            "etc/app.conf",
        ):
            self.assertNotIn(noise, ok.stderr, f"unexpected noise in quiet stderr: {noise}")
        for step in (
            "cinch: alpha: staging",
            "cinch: alpha: staging blobs",
            "cinch: alpha: syncing",
            "cinch: alpha: syncing blobs",
            "cinch: alpha: pushing",
            "cinch: alpha: running update",
            "cinch: alpha: running health",
        ):
            self.assertIn(step, ok.stderr)
        self.assertEqual((self.root / "etc/app.conf").read_text(), "v1\n")
        self.assertEqual((self.root / "usr/local/bin/payload").read_text(), "blob-bytes\n")
        self.assertEqual(
            log.read_text().splitlines(),
            [
                "HOOK QUIET=1 DRY=0",
                "UPDATE QUIET=1 ARGS=",
                "HEALTH QUIET=1",
            ],
        )

        # default non-quiet run passes CINCH_QUIET=0, and -v after tool name belongs to tool (no conflict with -q)
        log.unlink()
        normal = self.run_cinch(["-y", "run", "update", "--flag"])
        self.assertIn("UPDATE_STDOUT_NOISE", normal.stdout)
        self.assertIn("UPDATE_STDERR_NOISE", normal.stderr)
        self.assertEqual(log.read_text().strip(), "UPDATE QUIET=0 ARGS=--flag")

        log.unlink()
        q_tool_v = self.run_cinch(["-q", "-y", "run", "update", "-v"])
        self.assertEqual(q_tool_v.stdout, "")
        self.assertEqual(log.read_text().strip(), "UPDATE QUIET=1 ARGS=-v")

        # CINCH_QUIET=1 env var matches -q; read-only runs/hosts still print without requiring -y
        env_q = self.run_cinch(["-y", "run", "health"], extra_env={"CINCH_QUIET": "1"})
        self.assertEqual(env_q.stdout, "")
        self.assertNotIn("HEALTH_STDOUT_NOISE", env_q.stderr)
        self.assertEqual(self.run_cinch(["-q", "hosts"]).stdout.strip(), "alpha")
        self.assertEqual(len(self.run_cinch(["-q", "runs"]).stdout.strip().splitlines()), 1)

        # 5. failure auto-dumps ONLY the failed step's captured stdout+stderr (not prior passing steps)
        write_text(
            self.repo / "cinch.toml",
            (
                'hosts = ["alpha"]\n'
                'tasks = ["run update", "run fail-step", "run health"]\n'
                'layers = ["common", "hosts/{host}"]\n'
                'state = "var/lib/cinch"\n'
            ),
        )
        fail = self.run_cinch(["-q", "-y"], check=False)
        self.assertNotEqual(fail.returncode, 0)
        self.assertIn("cinch: alpha: running update", fail.stderr)
        self.assertIn("cinch: alpha: running fail-step", fail.stderr)
        self.assertNotIn("UPDATE_STDOUT_NOISE", fail.stderr)
        self.assertNotIn("UPDATE_STDERR_NOISE", fail.stderr)
        self.assertIn("FAIL_STEP_STDOUT", fail.stderr)
        self.assertIn("FAIL_STEP_STDERR", fail.stderr)
        self.assertNotIn("cinch: alpha: running health", fail.stderr)

        # with -k (--keep-going), failed step dumps output while subsequent passing step stays quiet
        keep = self.run_cinch(["-q", "-y", "-k"], check=False)
        self.assertNotEqual(keep.returncode, 0)
        self.assertIn("FAIL_STEP_STDOUT", keep.stderr)
        self.assertIn("FAIL_STEP_STDERR", keep.stderr)
        self.assertIn("cinch: alpha: running health", keep.stderr)
        self.assertNotIn("HEALTH_STDOUT_NOISE", keep.stderr)

        # failing hook during quiet push dumps hook stdout/stderr
        write_text(self.repo / "common/overlay/etc/app.conf", "v2\n")
        write_text(
            self.repo / "common/toolbox/bad-hook",
            "#!/bin/sh\nprintf 'BAD_HOOK_OUT\\n'\nprintf 'BAD_HOOK_ERR\\n' >&2\nexit 3\n",
            mode=0o755,
        )
        write_text(self.repo / "common/hooks", "etc/app.conf bad-hook\n")
        hook_fail = self.run_cinch(["-q", "-y", "push"], check=False)
        self.assertNotEqual(hook_fail.returncode, 0)
        self.assertIn("BAD_HOOK_OUT", hook_fail.stderr)
        self.assertIn("BAD_HOOK_ERR", hook_fail.stderr)

        # locked host during quiet send_stage dumps captured lock error and exits non-zero
        lock_dir = self.root / STATE_REL / "lock"
        lock_dir.mkdir(parents=True)
        try:
            locked = self.run_cinch(["-q", "-y", "push"], check=False)
            self.assertNotEqual(locked.returncode, 0)
            self.assertIn("locked", locked.stderr)
        finally:
            lock_dir.rmdir()

        # local host transport works in quiet mode too
        local_host = socket.gethostname().split(".")[0]
        local_root = self.tmp / "local-quiet-root"
        local_root.mkdir()
        write_text(self.repo / f"hosts/{local_host}/overlay/etc/local-q", "lq\n")
        write_text(self.repo / "common/hooks", "")
        local_ok = self.run_cinch(
            ["-q", "-y", "-H", local_host, "--root", str(local_root), "push"],
            use_root=False,
        )
        self.assertEqual(local_ok.stdout, "")
        self.assertIn(f"cinch: {local_host}: pushing", local_ok.stderr)
        self.assertNotIn("etc/local-q", local_ok.stderr)
        self.assertEqual((local_root / "etc/local-q").read_text(), "lq\n")

        # offline cinch-host -q enforces guards and works under busybox sh
        host_bin = self.root / STATE_REL / "stage/cinch-host"
        off_guard = subprocess.run(
            [str(host_bin), "-q", "push"], capture_output=True, text=True, check=False
        )
        self.assertNotEqual(off_guard.returncode, 0)
        off_conflict = subprocess.run(
            [str(host_bin), "-q", "-v", "-y", "push"], capture_output=True, text=True, check=False
        )
        self.assertNotEqual(off_conflict.returncode, 0)

        busybox = shutil.which("busybox")
        if busybox:
            sh_dir = self.tmp / "bb-quiet-bin"
            sh_dir.mkdir()
            os.symlink(busybox, sh_dir / "sh")
            bb_env = {"PATH": f"{sh_dir}:{os.environ['PATH']}"}
            bb_ok = self.run_cinch(["-q", "-y", "run", "health"], extra_env=bb_env)
            self.assertEqual(bb_ok.stdout, "")
            self.assertNotIn("HEALTH_STDOUT_NOISE", bb_ok.stderr)
            bb_fail = self.run_cinch(["-q", "-y", "run", "fail-step"], extra_env=bb_env, check=False)
            self.assertNotEqual(bb_fail.returncode, 0)
            self.assertIn("FAIL_STEP_STDOUT", bb_fail.stderr)
            self.assertIn("FAIL_STEP_STDERR", bb_fail.stderr)


if __name__ == "__main__":
    unittest.main()
