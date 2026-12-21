"""static checks on .github/workflows/release.yml and bump script to catch release bugs precommit."""

import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/release.yml"
RELEASE_NOTES = ROOT / ".github/release-notes.md"
BUMP_SCRIPT = ROOT / "scripts/bump.py"
MAKEFILE = ROOT / "Makefile"
MISE_TOML = ROOT / "mise.toml"
SHA_USES = re.compile(r"^\s*-?\s*uses:\s*([^\s#]+)")
FULL_SHA = re.compile(r"^[^@]+@[0-9a-f]{40}$")
BAD_TAG_GLOB = re.compile(r"v\[0-9\]\+")
EXPECTED_TARGETS = (
    "x86_64-unknown-linux-musl",
    "aarch64-unknown-linux-musl",
    "aarch64-apple-darwin",
    "x86_64-apple-darwin",
)
CANONICAL_MAKE_TARGETS = (
    "build",
    "lint",
    "test",
    "test-e2e",
    "precommit",
    "bump",
    "release",
    "clean",
    "clean-intermediates",
)


class ReleaseWorkflowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = WORKFLOW.read_text(encoding="utf-8")

    def test_exists_and_ascii(self):
        self.assertTrue(WORKFLOW.is_file())
        self.assertTrue(self.text.isascii(), "workflow must be ASCII only")

    def test_tag_glob_has_no_regex_plus(self):
        top = self.text.split("\njobs:", 1)[0]
        self.assertIsNone(
            BAD_TAG_GLOB.search(top),
            "github actions tag filters use glob syntax, not regex '+'",
        )
        self.assertIn("v[0-9]*.[0-9]*.[0-9]*", top)

    def test_actions_pinned_to_full_sha(self):
        uses = [m.group(1) for line in self.text.splitlines() if (m := SHA_USES.match(line))]
        self.assertTrue(uses, "expected at least one uses: step")
        for ref in uses:
            self.assertRegex(ref, FULL_SHA, f"action not pinned to 40-char sha: {ref}")

    def test_concurrency_and_least_privilege(self):
        self.assertIn("cancel-in-progress: false", self.text)
        # top-level permissions must be read-only (write belongs only on publish)
        top = self.text.split("\njobs:", 1)[0]
        self.assertIn("contents: read", top)
        self.assertNotIn("contents: write", top)

    def test_no_workflow_level_secrets(self):
        top = self.text.split("\njobs:", 1)[0]
        self.assertNotIn("secrets.", top, "scope secrets to individual steps, not workflow env")

    def test_uses_gh_release_and_checksums(self):
        self.assertNotIn("softprops/action-gh-release", self.text)
        self.assertIn("gh release create", self.text)
        self.assertIn("--verify-tag", self.text)
        self.assertIn("--generate-notes", self.text)
        self.assertIn("SHA256SUMS", self.text)

    def test_cargo_build_locked_and_static_musl(self):
        self.assertIn("cargo build --release --locked", self.text)
        self.assertIn("--remap-path-prefix", self.text)
        self.assertIn("rust-lld", self.text)
        self.assertIn("-C link-self-contained=yes", self.text)
        self.assertIn('MISE_AUTO_INSTALL: "0"', self.text)
        self.assertIn("install_args: rust", self.text)

    def test_unix_targets_and_reap_archive_naming(self):
        for target in EXPECTED_TARGETS:
            self.assertIn(target, self.text)
        self.assertNotIn("windows-msvc", self.text)
        self.assertIn('name="cinch-${GITHUB_REF_NAME}-${{ matrix.target }}"', self.text)
        self.assertIn('tar -C dist -czf "dist/${name}.tar.gz" "${name}"', self.text)

    def test_release_notes_and_reap_install(self):
        self.assertTrue(RELEASE_NOTES.is_file(), ".github/release-notes.md must exist")
        notes = RELEASE_NOTES.read_text(encoding="utf-8")
        self.assertTrue(notes.isascii(), "release-notes.md must be ASCII only")
        self.assertIn("## install", notes)
        self.assertIn("reap install github.com/khimaros/cinch", notes)
        self.assertIn("SHA256SUMS", notes)
        self.assertIn("## quick start", notes)

    def test_publish_prepends_release_notes(self):
        publish_section = self.text.split("\n  publish:", 1)[1]
        self.assertIn("actions/checkout@", publish_section)
        self.assertIn(".github/release-notes.md", publish_section)
        self.assertIn('--notes "$(cat .github/release-notes.md)" --generate-notes', publish_section)

    def test_makefile_canonical_targets_and_mise_tools(self):
        mk = MAKEFILE.read_text(encoding="utf-8")
        for target in CANONICAL_MAKE_TARGETS:
            self.assertRegex(
                mk,
                rf"(?m)^{re.escape(target)}\s*:",
                f"Makefile missing canonical target '{target}'",
            )
        self.assertRegex(mk, r"(?m)^release\s*:.*\bbuild\b")
        self.assertRegex(mk, r"(?m)^precommit\s*:.*\blint\b")
        mise_text = MISE_TOML.read_text(encoding="utf-8")
        for tool in ("rust", "python", "ruff", "shellcheck"):
            self.assertRegex(mise_text, rf"(?m)^{tool}\s*=")

    def test_manifest_version_matches_tag(self):
        check_section = self.text.split("\n  build:", 1)[0]
        self.assertIn(
            "GITHUB_REF_NAME#v",
            check_section,
            "check job must verify Cargo.toml version == tag",
        )
        self.assertIn(
            "Cargo.toml",
            check_section,
            "check job must read Cargo.toml version",
        )

    def test_no_build_rs_version_override(self):
        self.assertFalse(
            (ROOT / "build.rs").exists(),
            "build.rs should not override CARGO_PKG_VERSION",
        )
        main_rs = (ROOT / "src/main.rs").read_text(encoding="utf-8")
        self.assertNotIn("APP_VERSION", main_rs)

    def test_bump_script_file_only(self):
        self.assertTrue(BUMP_SCRIPT.is_file(), "scripts/bump.py must exist")
        with tempfile.TemporaryDirectory(prefix="cinch-bump-test-") as td:
            tmp = pathlib.Path(td)
            empty_cargo_home = tmp / "empty-cargo-home"
            empty_cargo_home.mkdir()
            env = os.environ.copy()
            env["CARGO_HOME"] = str(empty_cargo_home)

            shutil.copy2(ROOT / "Cargo.toml", tmp / "Cargo.toml")
            shutil.copy2(ROOT / "Cargo.lock", tmp / "Cargo.lock")
            shutil.copytree(ROOT / "src", tmp / "src")
            orig_lock = (tmp / "Cargo.lock").read_text(encoding="utf-8")

            # default bump is minor (0.1.0 -> 0.2.0) even with empty CARGO_HOME
            res = subprocess.run(
                [sys.executable, str(BUMP_SCRIPT), "--root", str(tmp)],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn('version = "0.2.0"', (tmp / "Cargo.toml").read_text(encoding="utf-8"))
            new_lock = (tmp / "Cargo.lock").read_text(encoding="utf-8")
            self.assertIn('name = "cinch"\nversion = "0.2.0"', new_lock)
            self.assertEqual(
                orig_lock.replace('name = "cinch"\nversion = "0.1.0"', 'name = "cinch"\nversion = "0.2.0"'),
                new_lock,
                "bump must patch only the local cinch package block in Cargo.lock",
            )
            self.assertIn("git tag v0.2.0", res.stdout)

            # patch bump (0.2.0 -> 0.2.1)
            res2 = subprocess.run(
                [sys.executable, str(BUMP_SCRIPT), "--root", str(tmp), "--level", "patch"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res2.returncode, 0, res2.stderr)
            self.assertIn('version = "0.2.1"', (tmp / "Cargo.toml").read_text(encoding="utf-8"))

            # major bump resets minor/patch (0.2.1 -> 1.0.0)
            res3 = subprocess.run(
                [sys.executable, str(BUMP_SCRIPT), "--root", str(tmp), "--level", "major"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res3.returncode, 0, res3.stderr)
            self.assertIn('version = "1.0.0"', (tmp / "Cargo.toml").read_text(encoding="utf-8"))

            # explicit version override
            res4 = subprocess.run(
                [sys.executable, str(BUMP_SCRIPT), "--root", str(tmp), "--version", "2.5.0"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res4.returncode, 0, res4.stderr)
            self.assertIn('version = "2.5.0"', (tmp / "Cargo.toml").read_text(encoding="utf-8"))
            self.assertIn(
                'name = "cinch"\nversion = "2.5.0"',
                (tmp / "Cargo.lock").read_text(encoding="utf-8"),
            )


if __name__ == "__main__":
    unittest.main()
