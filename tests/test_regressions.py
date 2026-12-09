"""Regression tests for bugs found in the v1.0.0 audit (Linux apply, installer script, Git backup audit)."""

from __future__ import annotations

import json
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tuxharbor import __repo_url__  # noqa: E402
from tuxharbor import linux_runner  # noqa: E402
from tuxharbor.generators.html_report import generate_html_report  # noqa: E402
from tuxharbor.generators.linux_script import generate_linux_script  # noqa: E402
from tuxharbor.scanners import projects as projects_mod  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]

LINUX_ENV = {
    "is_linux": True,
    "distro_name": "Test Linux",
    "distro_id": "test",
    "package_manager": "apt",
    "has_flatpak": True,
    "has_sudo": True,
    "desktop": "",
}

NATIVE_PLAN = {
    "prefer_flatpak": False,
    "apps": [
        {"target_linux_app": "Git", "type": "cli", "packages": {"apt": ["git"]}},
        {"target_linux_app": "VLC", "type": "app", "packages": {"apt": ["vlc"]}},
    ],
}


def _completed(rc: int = 0, stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout="", stderr=stderr)


class TestLinuxRunnerPrivilegesAndTimeouts(unittest.TestCase):
    def _apply(self, plan, run_mock, **kwargs):
        with mock.patch.object(linux_runner, "detect_linux_environment", return_value=dict(LINUX_ENV)), \
                mock.patch.object(linux_runner.subprocess, "run", run_mock):
            return linux_runner.apply_plan_on_linux(plan, dry_run=False, **kwargs)

    def test_graphical_mode_uses_pkexec_and_batches_native_packages(self) -> None:
        run_mock = mock.Mock(return_value=_completed(0))
        with mock.patch.object(linux_runner, "_privilege_prefix", return_value=["pkexec"]):
            res = self._apply(NATIVE_PLAN, run_mock, graphical=True)
        cmds = [c.args[0] for c in run_mock.call_args_list]
        self.assertEqual(len(cmds), 1, "graphical mode must ask for the admin password once, not once per app")
        self.assertEqual(cmds[0], ["pkexec", "apt-get", "install", "-y", "--", "git", "vlc"])
        self.assertEqual(sorted(res["succeeded"]), ["Git", "VLC"])
        self.assertEqual(res["failed"], [])

    def test_graphical_batch_failure_retries_each_app_individually(self) -> None:
        def fake_run(cmd, **_kw):
            return _completed(100, "E: Unable to locate package vlc") if "vlc" in cmd else _completed(0)

        run_mock = mock.Mock(side_effect=fake_run)
        with mock.patch.object(linux_runner, "_privilege_prefix", return_value=["pkexec"]):
            res = self._apply(NATIVE_PLAN, run_mock, graphical=True)
        self.assertEqual(res["succeeded"], ["Git"])
        self.assertEqual(res["failed"], ["VLC"])

    def test_terminal_mode_keeps_sudo_per_app(self) -> None:
        run_mock = mock.Mock(return_value=_completed(0))
        with mock.patch.object(linux_runner, "_privilege_prefix", return_value=["sudo"]):
            self._apply(NATIVE_PLAN, run_mock)
        cmds = [c.args[0] for c in run_mock.call_args_list]
        self.assertEqual(cmds, [
            ["sudo", "apt-get", "install", "-y", "--", "git"],
            ["sudo", "apt-get", "install", "-y", "--", "vlc"],
        ])

    def test_privilege_prefix_selection(self) -> None:
        def which_only(*names):
            return lambda b: f"/usr/bin/{b}" if b in names else None

        with mock.patch.object(linux_runner.os, "geteuid", return_value=1000, create=True):
            with mock.patch.object(linux_runner.shutil, "which", which_only("sudo", "pkexec")):
                self.assertEqual(linux_runner._privilege_prefix(graphical=True), ["pkexec"])
                self.assertEqual(linux_runner._privilege_prefix(graphical=False), ["sudo"])
            with mock.patch.object(linux_runner.shutil, "which", which_only("sudo")):
                self.assertEqual(linux_runner._privilege_prefix(graphical=True), ["sudo"])
        with mock.patch.object(linux_runner.os, "geteuid", return_value=0, create=True):
            with mock.patch.object(linux_runner.shutil, "which", which_only()):
                self.assertEqual(linux_runner._privilege_prefix(graphical=False), [])

    def test_install_steps_get_a_long_timeout(self) -> None:
        run_mock = mock.Mock(return_value=_completed(0))
        plan = {"apps": [{"target_linux_app": "VLC", "packages": {"flatpak": "org.videolan.VLC"}}]}
        self._apply(plan, run_mock)
        self.assertTrue(run_mock.call_args_list)
        for call in run_mock.call_args_list:
            self.assertGreaterEqual(call.kwargs["timeout"], 1800, "large Flatpak installs need far more than 5 minutes")

    def test_plan_target_distro_is_honoured_when_that_manager_exists(self) -> None:
        plan = {
            "target_distro": "dnf",
            "prefer_flatpak": False,
            "apps": [{"target_linux_app": "Git", "type": "cli", "packages": {"apt": ["git"], "dnf": ["git-core"]}}],
        }
        with mock.patch.object(linux_runner, "detect_linux_environment", return_value=dict(LINUX_ENV)), \
                mock.patch.object(linux_runner.shutil, "which", lambda b: f"/usr/bin/{b}"):
            res = linux_runner.apply_plan_on_linux(plan, dry_run=True)
        self.assertTrue(any("dnf install -y -- git-core" in ln for ln in res["logs"]), res["logs"])

    def test_malformed_plan_lists_do_not_crash(self) -> None:
        bad = {"apps": [], "vscode_extensions": 5, "npm_globals": True}
        info = linux_runner.inspect_plan_on_linux(bad)
        self.assertEqual(info["vscode_extensions_count"], 0)
        self.assertEqual(info["npm_globals_count"], 0)
        html = generate_html_report(payload={"matched": []}, plan={"apps": 5, "vscode_extensions": 5, "npm_globals": 5})
        self.assertIn("<html", html)


@unittest.skipUnless(shutil.which("bash") and platform.system() != "Windows", "needs a POSIX bash")
class TestInstallerScriptBehaviour(unittest.TestCase):
    def _run_script(self, script: str, stdin: str, fake_bins: dict[str, str]) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as tmp:
            bindir = Path(tmp) / "bin"
            bindir.mkdir()
            for name, body in fake_bins.items():
                f = bindir / name
                f.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
                f.chmod(0o755)
            for tool in ("grep", "cut", "tr"):
                real = shutil.which(tool)
                if real:
                    (bindir / tool).symlink_to(real)
            sh = Path(tmp) / "install.sh"
            sh.write_text(script, encoding="utf-8", newline="\n")
            return subprocess.run(
                [shutil.which("bash"), str(sh)],
                input=stdin,
                capture_output=True,
                text=True,
                timeout=20,
                env={"PATH": str(bindir), "HOME": tmp},
            )

    def test_typing_yes_confirms_instead_of_cancelling(self) -> None:
        script = generate_linux_script({"apps": []})
        for answer in ("yes\n", "YES\n", "y\n", "Y\n", "\n"):
            proc = self._run_script(script, answer, {})
            self.assertNotIn("Cancelled", proc.stdout, f"answer {answer!r} must be accepted")
            self.assertIn("Setup Complete", proc.stdout)
        for answer in ("n\n", "no\n", "maybe\n"):
            proc = self._run_script(script, answer, {})
            self.assertIn("Cancelled", proc.stdout, f"answer {answer!r} must cancel")

    def test_pacman_never_does_a_partial_upgrade(self) -> None:
        script = generate_linux_script({"apps": []})
        self.assertNotRegex(script, r"pacman -Sy(?!u)", "pacman -Sy without -u is an unsupported partial upgrade")
        self.assertIn("pacman -Syu --noconfirm", script)

    def test_target_distro_override_is_used_when_available(self) -> None:
        plan = {
            "target_distro": "dnf",
            "prefer_flatpak": False,
            "apps": [{"target_linux_app": "Git", "type": "cli", "packages": {"apt": ["git"], "dnf": ["git-core"]}}],
        }
        script = generate_linux_script(plan)
        fake = {"apt-get": "exit 0", "dnf": "exit 0", "sudo": 'exec "$@"'}
        proc = self._run_script(script.replace("DRY_RUN=0", "DRY_RUN=1", 1), "", fake)
        self.assertIn("dnf install -y -- git-core", proc.stdout, proc.stdout + proc.stderr)
        self.assertNotIn("apt-get install", proc.stdout)
        # Requested manager missing on the machine -> fall back to the detected one with a warning
        proc2 = self._run_script(script.replace("DRY_RUN=0", "DRY_RUN=1", 1), "", {"apt-get": "exit 0", "sudo": 'exec "$@"'})
        self.assertIn("apt-get install -y -- git", proc2.stdout, proc2.stdout + proc2.stderr)
        self.assertIn("[WARN]", proc2.stdout)


@unittest.skipUnless(shutil.which("git"), "git is required")
class TestGitBackupAudit(unittest.TestCase):
    def _git(self, cwd: Path, *args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.name=T", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *args],
            cwd=str(cwd), check=True, capture_output=True, timeout=30,
        )

    def _make_repo_with_remote(self, tmp: Path) -> Path:
        remote = tmp / "remote.git"
        self._git(tmp, "init", "--bare", "-q", str(remote))
        repo = tmp / "proj"
        repo.mkdir()
        self._git(repo, "init", "-q", "-b", "main")
        (repo / "package.json").write_text("{}", encoding="utf-8")
        self._git(repo, "add", ".")
        self._git(repo, "commit", "-q", "-m", "init")
        self._git(repo, "remote", "add", "origin", str(remote))
        self._git(repo, "push", "-q", "-u", "origin", "main")
        return repo

    def test_unpushed_commits_on_other_branches_and_stashes_are_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_s:
            repo = self._make_repo_with_remote(Path(tmp_s))
            clean = projects_mod._analyze_single_project(repo)
            self.assertEqual(clean.unpushed_count, 0)
            self.assertEqual(clean.backup_warnings, [])

            # A commit on a side branch that was never pushed, while main stays in sync
            self._git(repo, "checkout", "-q", "-b", "feature")
            (repo / "a.txt").write_text("a", encoding="utf-8")
            self._git(repo, "add", ".")
            self._git(repo, "commit", "-q", "-m", "wip")
            self._git(repo, "checkout", "-q", "main")
            # And a stash
            (repo / "package.json").write_text('{"x":1}', encoding="utf-8")
            self._git(repo, "stash")

            finding = projects_mod._analyze_single_project(repo)
            self.assertEqual(finding.unpushed_count, 1)
            msgs = " | ".join(w["message"] for w in finding.backup_warnings)
            self.assertIn("not pushed", msgs)
            self.assertIn("stash", msgs.lower())

    def test_git_failure_or_timeout_is_never_reported_as_clean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_s:
            repo = self._make_repo_with_remote(Path(tmp_s))
            (repo / "dirty.txt").write_text("x", encoding="utf-8")
            real_run = subprocess.run

            def flaky_run(cmd, **kw):
                if "status" in cmd:
                    raise subprocess.TimeoutExpired(cmd, kw.get("timeout", 1))
                return real_run(cmd, **kw)

            with mock.patch.object(projects_mod.subprocess, "run", flaky_run):
                finding = projects_mod._analyze_single_project(repo)
            msgs = " | ".join(w["message"] for w in finding.backup_warnings)
            self.assertIn("Could not verify", msgs)

    def test_missing_git_binary_does_not_claim_no_remote(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_s:
            repo = self._make_repo_with_remote(Path(tmp_s))
            with mock.patch.object(projects_mod.shutil, "which", lambda _b: None):
                finding = projects_mod._analyze_single_project(repo)
            msgs = " | ".join(w["message"] for w in finding.backup_warnings)
            self.assertNotIn("no remote configured", msgs)
            self.assertIn("Git is not installed", msgs)


class TestCatalogAndMetadata(unittest.TestCase):
    def test_no_apt_package_names_that_are_gone_from_current_ubuntu(self) -> None:
        data = json.loads((ROOT / "tuxharbor" / "data" / "catalog.json").read_text(encoding="utf-8"))
        apt_names: set[str] = set()
        for app in data["apps"]:
            sources = [app.get("linux_packages") or {}] + [a.get("packages") or {} for a in app.get("alternatives", [])]
            for src in sources:
                raw = src.get("apt") or []
                apt_names.update(raw if isinstance(raw, list) else str(raw).split())
        self.assertNotIn("qemu-kvm", apt_names, "removed from Ubuntu 24.04 / Debian 12; use qemu-system-x86")
        self.assertNotIn("steam", apt_names, "the Debian/Ubuntu package is steam-installer")

    def test_repo_url_points_at_the_real_repository(self) -> None:
        self.assertEqual(__repo_url__, "https://github.com/FL4K901/TuxHarbor")
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertNotRegex(readme, re.compile(r"github\.com/tuxharbor/tuxharbor", re.IGNORECASE))


if __name__ == "__main__":
    unittest.main()
