"""Linux-side execution & verification engine for TuxHarbor migration plans."""

from __future__ import annotations

import os
import platform
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable

from tuxharbor.models import (
    is_safe_flatpak_id,
    is_safe_https_url,
    is_safe_npm_package,
    is_safe_package_name,
    is_safe_vscode_extension,
)


# Large Flatpak runtimes and first-time distro installs routinely take longer than a few minutes
INSTALL_TIMEOUT_SECONDS = 3600

PM_BINARIES: dict[str, str] = {"apt": "apt-get", "dnf": "dnf", "pacman": "pacman", "zypper": "zypper"}


def _privilege_prefix(graphical: bool = False) -> list[str]:
    """Pick how to elevate package-manager commands.

    A GUI started from a desktop launcher has no terminal, so `sudo` cannot ask for a password there;
    `pkexec` shows the desktop's own authentication dialog instead. Already-root sessions on systems
    without sudo (e.g. containers) need no prefix at all.
    """
    geteuid = getattr(os, "geteuid", None)
    is_root = bool(geteuid is not None and geteuid() == 0)
    if is_root and not shutil.which("sudo"):
        return []
    if graphical and not is_root and shutil.which("pkexec"):
        return ["pkexec"]
    return ["sudo"]


def _resolve_package_manager(detected: str, plan: dict[str, Any]) -> str:
    """Honour the plan's explicit target_distro when that package manager really exists on this system."""
    target = str(plan.get("target_distro", "auto") or "auto").lower()
    if target in PM_BINARIES and target != detected and shutil.which(PM_BINARIES[target]):
        return target
    return detected


def _str_list(raw: Any) -> list[str]:
    return [x for x in raw if isinstance(x, str)] if isinstance(raw, list) else []


def detect_linux_environment() -> dict[str, Any]:
    """Detect Linux distro, package manager, Flatpak availability, and desktop environment."""
    is_linux = platform.system() == "Linux"
    distro_name = platform.platform()
    distro_id = ""

    os_release = Path("/etc/os-release")
    if is_linux and os_release.is_file():
        try:
            for line in os_release.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("PRETTY_NAME="):
                    distro_name = line.split("=", 1)[1].strip().strip('"')
                elif line.startswith("ID="):
                    distro_id = line.split("=", 1)[1].strip().strip('"')
        except OSError:
            pass

    pm = ""
    if is_linux:
        for candidate, binary in [
            ("apt", "apt-get"),
            ("dnf", "dnf"),
            ("pacman", "pacman"),
            ("zypper", "zypper"),
        ]:
            if shutil.which(binary):
                pm = candidate
                break

    return {
        "is_linux": is_linux,
        "distro_name": distro_name,
        "distro_id": distro_id,
        "package_manager": pm,
        "has_flatpak": bool(shutil.which("flatpak")),
        "has_sudo": bool(shutil.which("sudo")),
        "desktop": os.environ.get("XDG_CURRENT_DESKTOP", ""),
    }


def _installed_flatpaks() -> set[str]:
    flatpak_bin = shutil.which("flatpak")
    if not flatpak_bin:
        return set()
    try:
        res = subprocess.run(
            [flatpak_bin, "list", "--app", "--columns=application"],
            capture_output=True,
            text=True,
            timeout=10,
            shell=False,
        )
        if res.returncode == 0:
            return {ln.strip() for ln in res.stdout.splitlines() if ln.strip()}
    except (OSError, subprocess.TimeoutExpired):
        pass
    return set()


def _safe_pm_list(raw_pkgs: Any) -> list[str]:
    if not isinstance(raw_pkgs, list):
        return []
    return [p.strip() for p in raw_pkgs if isinstance(p, str) and is_safe_package_name(p.strip())]


def _pm_install_cmd(pm: str, pkgs: list[str], prefix: list[str] | None = None) -> list[str]:
    safe = _safe_pm_list(pkgs)
    if not safe:
        return []
    elevate = ["sudo"] if prefix is None else list(prefix)
    if pm == "apt":
        return [*elevate, "apt-get", "install", "-y", "--", *safe]
    if pm == "dnf":
        return [*elevate, "dnf", "install", "-y", "--", *safe]
    if pm == "pacman":
        return [*elevate, "pacman", "-S", "--needed", "--noconfirm", "--", *safe]
    if pm == "zypper":
        return [*elevate, "zypper", "--non-interactive", "install", "--", *safe]
    return []


def _pm_install_cmd_str(pm: str, pkgs: list[str]) -> str:
    return " ".join(_pm_install_cmd(pm, pkgs))


def inspect_plan_on_linux(plan: dict[str, Any]) -> dict[str, Any]:
    """Inspect a migration-plan.json against the current system and preview safe actions."""
    if not isinstance(plan, dict):
        raise ValueError("Invalid migration plan format (expected JSON object).")
    env = detect_linux_environment()
    pm = _resolve_package_manager(env["package_manager"], plan) if env["package_manager"] else ""
    prefer_flatpak = bool(plan.get("prefer_flatpak", True))
    installed_fp = _installed_flatpaks() if env["is_linux"] else set()

    raw_apps = plan.get("apps", [])
    apps_list = [a for a in raw_apps if isinstance(a, dict)] if isinstance(raw_apps, list) else []

    items_status: list[dict[str, Any]] = []
    for app in apps_list:
        name = str(app.get("target_linux_app", "App"))
        raw_pkgs = app.get("packages", {})
        pkgs = raw_pkgs if isinstance(raw_pkgs, dict) else {}
        app_type = str(app.get("type", "app"))

        fp_raw = str(pkgs.get("flatpak", "")).strip()
        fp_id = fp_raw if is_safe_flatpak_id(fp_raw) else ""
        pm_pkgs = _safe_pm_list(pkgs.get(pm, [])) if pm else []
        url_raw = str(pkgs.get("official_url", "")).strip()
        official_url = url_raw if is_safe_https_url(url_raw) else ""

        installed = False
        action = "manual"
        command_preview = ""

        if app_type == "web":
            action = "web"
            command_preview = official_url
        elif app_type == "cli" and pm and pm_pkgs:
            action = pm
            command_preview = _pm_install_cmd_str(pm, pm_pkgs)
            installed = bool(shutil.which(pm_pkgs[0]))
        elif prefer_flatpak and fp_id:
            action = "flatpak"
            command_preview = f"flatpak install -y flathub {fp_id}"
            installed = fp_id in installed_fp
        elif pm and pm_pkgs:
            action = pm
            command_preview = _pm_install_cmd_str(pm, pm_pkgs)
            installed = bool(shutil.which(pm_pkgs[0]))
        elif fp_id:
            action = "flatpak"
            command_preview = f"flatpak install -y flathub {fp_id}"
            installed = fp_id in installed_fp
        elif official_url:
            action = "manual"
            command_preview = official_url

        items_status.append(
            {
                "source_windows_app": str(app.get("source_windows_app", "")),
                "target_linux_app": name,
                "action": action,
                "command_preview": command_preview,
                "installed": installed,
            }
        )

    valid_exts = [e for e in _str_list(plan.get("vscode_extensions")) if is_safe_vscode_extension(e.strip())]
    valid_npm = [p for p in _str_list(plan.get("npm_globals")) if is_safe_npm_package(p.strip())]

    return {
        "environment": env,
        "items": items_status,
        "vscode_extensions_count": len(valid_exts),
        "npm_globals_count": len(valid_npm),
    }


def apply_plan_on_linux(
    plan: dict[str, Any],
    dry_run: bool = True,
    log_callback: Callable[[str], None] | None = None,
    graphical: bool = False,
) -> dict[str, Any]:
    """Apply or dry-run a TuxHarbor migration plan natively on Linux (strictly shell=False).

    Pass graphical=True from the desktop GUI: elevation then goes through pkexec (no terminal needed)
    and distro packages are installed in one transaction so the user authenticates once.
    """
    if not isinstance(plan, dict):
        raise ValueError("Invalid migration plan format (expected JSON object).")
    env = detect_linux_environment()
    if not env["is_linux"] and not dry_run:
        raise RuntimeError("Live installation can only run on Linux. Use Dry Run to preview on Windows/macOS.")

    pm = _resolve_package_manager(env["package_manager"] or "apt", plan)
    prefer_flatpak = bool(plan.get("prefer_flatpak", True))
    prefix = _privilege_prefix(graphical=graphical)
    batch_native = graphical and not dry_run and prefix == ["pkexec"]
    native_batch: list[tuple[str, list[str]]] = []
    logs: list[str] = []
    succeeded: list[str] = []
    failed: list[str] = []
    manual: list[dict[str, str]] = []

    def emit(line: str) -> None:
        logs.append(line)
        if log_callback:
            try:
                log_callback(line)
            except Exception:
                pass

    def run_cmd(cmd: list[str]) -> tuple[bool, str]:
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=INSTALL_TIMEOUT_SECONDS, shell=False)
        except subprocess.TimeoutExpired:
            return False, f"timed out after {INSTALL_TIMEOUT_SECONDS // 60} minutes"
        except OSError as exc:
            return False, str(exc)
        if res.returncode == 0:
            return True, ""
        return False, " ".join((res.stderr or res.stdout or "").strip().splitlines()[-1:])

    def exec_step(label: str, cmd: list[str]) -> None:
        if not cmd:
            return
        cmd_str = shlex.join(cmd)
        if dry_run:
            emit(f"[dry-run] {label}: {cmd_str}")
            succeeded.append(label)
            return
        emit(f"[run] {label}: {cmd_str}")
        ok, err = run_cmd(cmd)
        if ok:
            emit(f"[ok] {label}")
            succeeded.append(label)
        else:
            emit(f"[fail] {label}: {err}")
            failed.append(label)

    def install_native(label: str, pkgs: list[str]) -> None:
        if batch_native:
            native_batch.append((label, pkgs))
        else:
            exec_step(label, _pm_install_cmd(pm, pkgs, prefix))

    raw_apps = plan.get("apps", [])
    apps_list = [a for a in raw_apps if isinstance(a, dict)] if isinstance(raw_apps, list) else []

    # Ensure Flathub if any valid Flatpak app is present
    needs_flatpak = any(
        isinstance(a.get("packages"), dict)
        and is_safe_flatpak_id(str(a["packages"].get("flatpak", "")).strip())
        for a in apps_list
        if a.get("type") != "web"
    )
    if needs_flatpak:
        if not env["has_flatpak"]:
            exec_step("Flatpak", _pm_install_cmd(pm, ["flatpak"], prefix))
        exec_step(
            "Flathub Remote",
            [
                "flatpak",
                "remote-add",
                "--if-not-exists",
                "flathub",
                "https://dl.flathub.org/repo/flathub.flatpakrepo",
            ],
        )

    for app in apps_list:
        name = str(app.get("target_linux_app", "App"))
        raw_pkgs = app.get("packages", {})
        pkgs = raw_pkgs if isinstance(raw_pkgs, dict) else {}
        app_type = str(app.get("type", "app"))

        fp_raw = str(pkgs.get("flatpak", "")).strip()
        if fp_raw and not is_safe_flatpak_id(fp_raw):
            emit(f"[skip] Rejected unsafe Flatpak ID for {name}")
            fp_id = ""
        else:
            fp_id = fp_raw

        raw_pm_pkgs = pkgs.get(pm, [])
        pm_pkgs = _safe_pm_list(raw_pm_pkgs)
        if isinstance(raw_pm_pkgs, list) and len(pm_pkgs) < len(raw_pm_pkgs):
            emit(f"[skip] Rejected unsafe package token(s) for {name}")

        url_raw = str(pkgs.get("official_url", "")).strip()
        url = url_raw if is_safe_https_url(url_raw) else ""

        if app_type == "web":
            if url:
                manual.append({"name": name, "kind": "web", "url": url})
            continue

        if app_type == "cli" and pm_pkgs:
            install_native(name, pm_pkgs)
        elif prefer_flatpak and fp_id:
            exec_step(name, ["flatpak", "install", "-y", "flathub", fp_id])
        elif pm_pkgs:
            install_native(name, pm_pkgs)
        elif fp_id:
            exec_step(name, ["flatpak", "install", "-y", "flathub", fp_id])
        elif url:
            manual.append({"name": name, "kind": "manual", "url": url})

    # Graphical mode: one elevated transaction (one password prompt) for every distro package.
    # If that transaction fails (e.g. one package name is unknown), retry per app to isolate the culprit.
    if len(native_batch) == 1:
        exec_step(native_batch[0][0], _pm_install_cmd(pm, native_batch[0][1], prefix))
    elif native_batch:
        all_pkgs = list(dict.fromkeys(p for _, pkgs in native_batch for p in pkgs))
        batch_cmd = _pm_install_cmd(pm, all_pkgs, prefix)
        emit(f"[run] System packages ({len(native_batch)} apps): {shlex.join(batch_cmd)}")
        ok, err = run_cmd(batch_cmd)
        if ok:
            for label, _ in native_batch:
                emit(f"[ok] {label}")
                succeeded.append(label)
        else:
            emit(f"[info] Combined install failed ({err}); retrying each app separately...")
            for label, pkgs in native_batch:
                exec_step(label, _pm_install_cmd(pm, pkgs, prefix))

    # VS Code extensions
    code_bin = shutil.which("code")
    raw_exts = plan.get("vscode_extensions", [])
    for raw_ext in (raw_exts if isinstance(raw_exts, list) else []):
        if not isinstance(raw_ext, str):
            continue
        ext = raw_ext.strip()
        if not is_safe_vscode_extension(ext):
            emit("[skip] Rejected unsafe VS Code extension ID")
            continue
        if code_bin or dry_run:
            exec_step(f"VS Code ext: {ext}", [code_bin or "code", "--install-extension", ext, "--force"])

    # Global npm packages (strictly validated)
    npm_bin = shutil.which("npm")
    raw_npms = plan.get("npm_globals", [])
    for raw_pkg in (raw_npms if isinstance(raw_npms, list) else []):
        if not isinstance(raw_pkg, str):
            continue
        pkg = raw_pkg.strip()
        if not is_safe_npm_package(pkg):
            emit("[skip] Rejected unsafe npm package name")
            continue
        if npm_bin or dry_run:
            exec_step(f"npm global: {pkg}", [npm_bin or "npm", "install", "-g", "--", pkg])

    return {
        "dry_run": dry_run,
        "environment": env,
        "succeeded": succeeded,
        "failed": failed,
        "manual": manual,
        "logs": logs,
    }
