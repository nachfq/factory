#!/usr/bin/env python3
"""Install Factory's preview integration without changing Herdr configuration."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins/previews"
START = "<!-- factory:previews -->"
END = "<!-- /factory:previews -->"


def guidance_content(original, body):
    block = START + "\n" + body.strip() + "\n" + END
    if original.count(START) != original.count(END) or original.count(START) > 1:
        raise RuntimeError(
            "Malformed Factory preview guidance markers; original file preserved"
        )
    if START in original:
        first = original.index(START)
        last = original.index(END, first) + len(END)
        return original[:first] + block + original[last:]
    return (
        original
        + ("" if not original or original.endswith("\n") else "\n")
        + "\n"
        + block
        + "\n"
    )


def guidance_targets():
    codex = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    pi = Path(os.environ.get("PI_CODING_AGENT_DIR") or Path.home() / ".pi/agent")
    for label, directory, names in [
        ("codex", codex, ["AGENTS.override.md", "AGENTS.md"]),
        (
            "pi",
            pi,
            ["AGENTS.override.md", "AGENTS.md", "AGENTS.MD", "CLAUDE.md", "CLAUDE.MD"],
        ),
    ]:
        path = next(
            (
                directory / name
                for name in names
                if (directory / name).is_file()
                and (directory / name).read_text().strip()
            ),
            directory / "AGENTS.md",
        )
        yield label, path


def install():
    state = (
        Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
        / "factory"
    )
    ledger = state / "previews-install.json"
    previous = json.loads(ledger.read_text()) if ledger.exists() else {}
    links = {
        Path.home() / ".local/bin/factory-preview": PLUGIN / "preview.py",
        Path.home() / ".agents/skills/browser-preview": ROOT / "skills/browser-preview",
    }
    for target, source in links.items():
        if (
            os.path.lexists(target)
            and (not target.is_symlink() or target.resolve() != source.resolve())
            and (
                not target.is_symlink()
                or str(target.readlink()) != previous.get(str(target))
            )
        ):
            raise RuntimeError(f"Existing unrelated file: {target}")
    body = (ROOT / "config/agent-previews.md").read_text()
    guidance = []
    for label, path in guidance_targets():
        old = path.read_text() if path.exists() else ""
        guidance.append((label, path, old, guidance_content(old, body)))
    sys.path.insert(0, str(PLUGIN))
    from deployment import retire_legacy
    retire_legacy()
    for target, source in links.items():
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_symlink() and target.resolve() == source.resolve():
            continue
        if target.is_symlink():
            target.unlink()
        target.symlink_to(source, target_is_directory=source.is_dir())
    backup = state / "backups" / ("previews-" + str(time.time_ns()))
    for label, path, old, new in guidance:
        if old == new:
            continue
        if path.exists():
            backup.mkdir(parents=True, exist_ok=True)
            saved = backup / (label + "-instructions.md")
            saved.write_text(old)
            saved.chmod(0o600)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(new)
    state.mkdir(parents=True, exist_ok=True)
    ledger.write_text(json.dumps({str(k): str(v) for k, v in links.items()}) + "\n")
    subprocess.run(["herdr", "plugin", "link", str(PLUGIN)], check=True)
    if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        install_service()
    print("Installed Factory previews (Python + OpenSSH; no external backend)")


def install_service():
    directory = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd/user"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "factory-previews.service"
    content = ("# Managed by Factory install-previews\n[Unit]\n"
               "Description=Factory private SSH previews\nAfter=graphical-session.target network.target\nPartOf=graphical-session.target\n\n[Service]\n"
               "Type=simple\nExecStart=python3 " + str(PLUGIN / "preview.py") + " --watch\n"
               "Restart=on-failure\nRestartSec=5\nTimeoutStopSec=20\n"
               "NoNewPrivileges=true\nUMask=0077\n\n[Install]\nWantedBy=graphical-session.target\n")
    if path.exists() and "# Managed by Factory install-previews" not in path.read_text():
        raise RuntimeError("Existing unrelated systemd service: " + str(path))
    path.write_text(content)
    old_link = directory / "default.target.wants/factory-previews.service"
    if old_link.is_symlink() and old_link.resolve() == path.resolve():
        old_link.unlink()
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "--user", "enable", "--now", "factory-previews.service"], check=True)


if __name__ == "__main__":
    install()
