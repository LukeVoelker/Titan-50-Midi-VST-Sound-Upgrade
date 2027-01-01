"""
USB sticks for exporting recordings: list them (lsblk), mount and unmount them as the kiosk user (udisksctl,
allowed for the seat's logged-in user by udisks' polkit rules), and a safe folder on them to write into.
Demo mode (no lsblk) answers with one pretend stick under the temp folder.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import config


def _run(argv: list[str], timeout: float = 20) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)


def list_sticks() -> list[dict]:
    """[{path, label, size, fstype, mountpoint}] for every partition of a USB disk with a filesystem."""
    if config.DEMO or not shutil.which("lsblk"):
        if config.DEMO:
            d = Path(tempfile.gettempdir()) / "soundjam-demo-stick"
            d.mkdir(parents=True, exist_ok=True)
            return [{"path": "/dev/sdz1", "label": "DEMO STICK", "size": "14.9G", "fstype": "vfat", "mountpoint": str(d)}]
        return []
    try:
        res = _run(["lsblk", "-J", "-o", "NAME,PATH,TYPE,TRAN,RM,FSTYPE,LABEL,SIZE,MOUNTPOINT,HOTPLUG"])
        data = json.loads(res.stdout or "{}")
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    return parse_lsblk(data)


def parse_lsblk(data: dict) -> list[dict]:
    out = []

    def walk(dev: dict, parent_usb: bool) -> None:
        usb = parent_usb or str(dev.get("tran") or "") == "usb" or bool(dev.get("rm")) or bool(dev.get("hotplug"))
        if dev.get("type") == "part" and usb and dev.get("fstype"):
            out.append({"path": dev.get("path") or f"/dev/{dev.get('name')}", "label": dev.get("label") or "",
                        "size": dev.get("size") or "", "fstype": dev.get("fstype") or "",
                        "mountpoint": dev.get("mountpoint") or ""})
        for child in dev.get("children") or []:
            walk(child, usb)
    for dev in data.get("blockdevices") or []:
        walk(dev, False)
    return out


def describe(stick: dict) -> str:
    name = stick.get("label") or stick.get("path", "").rsplit("/", 1)[-1]
    return f"USB stick {name}  ({stick.get('size', '?')}, {stick.get('fstype', '?')})"


def mount(stick: dict) -> str | None:
    """The stick's mount point, mounting it if needed. None when it cannot be mounted."""
    if stick.get("mountpoint"):
        return stick["mountpoint"]
    if config.DEMO or not shutil.which("udisksctl"):
        return None
    try:
        res = _run(["udisksctl", "mount", "-b", stick["path"], "--no-user-interaction"], timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    # "Mounted /dev/sdb1 at /media/soundjam/STICK" (older udisks end the line with a full stop)
    text = (res.stdout or "").strip()
    if " at " in text:
        mp = text.split(" at ", 1)[1].strip().rstrip(".")
        if os.path.isdir(mp):
            return mp
    for s in list_sticks():
        if s["path"] == stick["path"] and s["mountpoint"]:
            return s["mountpoint"]
    return None


def unmount(stick: dict) -> bool:
    if config.DEMO or not shutil.which("udisksctl"):
        return True
    try:
        subprocess.run(["sync"], timeout=120)
        res = _run(["udisksctl", "unmount", "-b", stick["path"], "--no-user-interaction"], timeout=60)
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def export_root(mountpoint: str) -> Path:
    """Where recordings go on a stick: SoundJam/Recordings, next to the Drums / Keys folders a Library stick has."""
    root = Path(mountpoint) / "SoundJam" / "Recordings"
    root.mkdir(parents=True, exist_ok=True)
    return root
