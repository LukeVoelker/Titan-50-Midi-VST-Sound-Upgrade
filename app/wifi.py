"""
SoundJam - Wi-Fi from the panel: what the instrument is connected to (the signal icon at the top right, the
Settings row), the networks around it, joining one with a password typed on the screen, forgetting it.

The privileged parts run in /usr/local/bin/soundjam-wifi (root via sudo -n, allowed by setup.sh's sudoers line):
`scan` prints the raw `iw dev <if> scan` output (parsed here), `join "SSID" "password"` writes the netplan file
and waits for an address, `forget` removes it. The cheap, frequent read (signal strength) needs no root:
/proc/net/wireless, plus `iw dev <if> link` for the network's name.

In demo mode (the PC, the tests) everything is faked: one adapter, a few networks, the join always succeeds
unless the password is "wrong".
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import config

log = logging.getLogger("soundjam.wifi")

HELPER = "/usr/local/bin/soundjam-wifi"
DEMO_NETWORKS = [{"name": "SoundJam Demo", "signal": 72, "secured": True},
                 {"name": "Neighbour 5G", "signal": 41, "secured": True},
                 {"name": "Cafe Free", "signal": 23, "secured": False}]
DEMO_SSID = "SoundJam Demo"
_demo_joined = {"ssid": DEMO_SSID}


# --------------------------------------------------------------------------- #
# adapters and the current link
# --------------------------------------------------------------------------- #

def adapters() -> tuple[list[str], list[str]]:
    """(wireless interfaces, wired interfaces with a cable in)."""
    if config.DEMO:
        return ["wlan0"], []
    wireless, wired = [], []
    root = Path("/sys/class/net")
    if not root.is_dir():
        return wireless, wired
    for d in sorted(root.iterdir()):
        name = d.name
        if name == "lo" or name.startswith(("veth", "docker", "br-", "virbr", "tun", "tap")):
            continue
        if (d / "wireless").is_dir() or (d / "phy80211").exists():
            wireless.append(name)
            continue
        try:
            if (d / "type").read_text().strip() == "1" and (d / "carrier").read_text().strip() == "1":
                wired.append(name)
        except OSError:
            continue
    return wireless, wired


def percent_from_dbm(dbm: float) -> int:
    """-100 dBm = 0 %, -50 dBm = 100 % (the usual straight line)."""
    return max(0, min(100, int(round(2 * (dbm + 100)))))


def parse_proc_wireless(text: str) -> dict[str, int]:
    """/proc/net/wireless -> {interface: signal percent}. Link quality is out of 70 on Linux drivers; the level
    column (dBm) is used when the quality is missing."""
    out: dict[str, int] = {}
    for line in text.splitlines():
        m = re.match(r"\s*(\S+):\s*\S+\s+(-?\d+)\.?\s+(-?\d+)\.?", line)
        if not m:
            continue
        iface, quality, level = m.group(1), int(m.group(2)), int(m.group(3))
        if quality > 0:
            out[iface] = max(0, min(100, int(round(quality * 100 / 70))))
        elif level < 0:
            out[iface] = percent_from_dbm(level)
        else:
            out[iface] = 0
    return out


def _unescape(s: str) -> str:
    """iw prints non-ASCII SSID bytes as \\xNN."""
    if "\\x" not in s:
        return s
    try:
        raw = re.sub(r"\\x([0-9a-fA-F]{2})", lambda m: chr(int(m.group(1), 16)), s)
        return raw.encode("latin-1", "ignore").decode("utf-8", "replace")
    except (UnicodeError, ValueError):
        return s


def parse_status(text: str) -> dict | None:
    """`iw dev <if> link` -> {"ssid", "signal"} or None when not connected."""
    if not text or "Not connected" in text:
        return None
    ssid = re.search(r"^\s*SSID:\s*(.+?)\s*$", text, re.M)
    sig = re.search(r"^\s*signal:\s*(-?\d+(?:\.\d+)?)\s*dBm", text, re.M)
    if not ssid and not re.search(r"^Connected to", text, re.M):
        return None
    return {"ssid": _unescape(ssid.group(1)) if ssid else "",
            "signal": percent_from_dbm(float(sig.group(1))) if sig else None}


def _run(argv: list[str], timeout: float) -> tuple[int, str]:
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, errors="replace")
        return r.returncode, r.stdout + ("\n" + r.stderr if r.stderr.strip() else "")
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, str(exc)


def quick_status() -> dict:
    """What the top bar shows, cheap enough for every 10 s: kind 'wifi' | 'wired' | 'none', the network and its
    signal (None = adapter present, nothing joined)."""
    if config.DEMO:
        ssid = _demo_joined["ssid"]
        net = next((n for n in DEMO_NETWORKS if n["name"] == ssid), None)
        return {"kind": "wifi", "iface": "wlan0", "ssid": ssid if net else "", "signal": net["signal"] if net else None,
                "wired": False, "when": time.time()}
    wireless, wired = adapters()
    st = {"kind": "wifi" if wireless else ("wired" if wired else "none"), "iface": wireless[0] if wireless else "",
          "ssid": "", "signal": None, "wired": bool(wired), "when": time.time()}
    if not wireless:
        return st
    try:
        levels = parse_proc_wireless(Path("/proc/net/wireless").read_text())
    except OSError:
        levels = {}
    iface = next((i for i in wireless if i in levels), wireless[0])
    st["iface"] = iface
    if shutil.which("iw"):
        rc, out = _run(["iw", "dev", iface, "link"], 3)
        link = parse_status(out) if rc == 0 else None
        if link:
            st["ssid"] = link["ssid"]
            st["signal"] = levels.get(iface, link["signal"])
    elif iface in levels:
        st["signal"] = levels[iface]
    return st


def describe(st: dict | None) -> str:
    """One short line for the Settings row."""
    if not st:
        return "checking…"
    if st.get("kind") == "none":
        return "no Wi-Fi adapter" + (" · wired" if st.get("wired") else "")
    if st.get("kind") == "wired":
        return "wired (no Wi-Fi adapter)"
    if st.get("ssid"):
        sig = st.get("signal")
        return st["ssid"] + (f" · {sig} %" if sig is not None else "")
    return "not connected" + (" · wired" if st.get("wired") else " · tap to choose a network")


# --------------------------------------------------------------------------- #
# the networks around: scan
# --------------------------------------------------------------------------- #

def parse_scan(text: str) -> list[dict]:
    """Raw `iw dev <if> scan` (or `iwlist scanning`) -> [{"name", "signal", "secured"}], strongest first, one
    entry per name, hidden networks (empty name) left out."""
    best: dict[str, dict] = {}
    cur: dict | None = None

    def close() -> None:
        if cur and cur.get("name"):
            old = best.get(cur["name"])
            if old is None or cur["signal"] > old["signal"]:
                best[cur["name"]] = dict(cur)
    for raw in text.splitlines():
        line = raw.strip()
        if raw.startswith("BSS ") or re.match(r"Cell \d+ - Address", line):
            close()
            cur = {"name": "", "signal": 0, "secured": False}
            continue
        if cur is None:
            continue
        m = re.match(r"SSID:\s*(.*)$", line)
        if m:
            cur["name"] = _unescape(m.group(1).strip())
            continue
        m = re.match(r'ESSID:"(.*)"$', line)
        if m:
            cur["name"] = m.group(1)
            continue
        m = re.match(r"signal:\s*(-?\d+(?:\.\d+)?)\s*dBm", line)
        if m:
            cur["signal"] = percent_from_dbm(float(m.group(1)))
            continue
        m = re.search(r"Signal level=(-?\d+)\s*dBm", line)
        if m:
            cur["signal"] = percent_from_dbm(float(m.group(1)))
            continue
        m = re.search(r"Quality=(\d+)/(\d+)", line)
        if m and not cur["signal"]:
            cur["signal"] = int(int(m.group(1)) * 100 / max(1, int(m.group(2))))
        if line.startswith(("RSN:", "WPA:")) or "Privacy" in line or "Encryption key:on" in line or "WPA2" in line:
            cur["secured"] = True
    close()
    return sorted(best.values(), key=lambda n: (-n["signal"], n["name"].lower()))


def scan() -> tuple[list[dict], str]:
    """The networks in range (takes a few seconds). ([], reason) when it could not look."""
    if config.DEMO:
        time.sleep(0.3)
        return [dict(n) for n in DEMO_NETWORKS], ""
    if not sys.platform.startswith("linux"):
        return [], "no Wi-Fi here"
    if not os.path.exists(HELPER):
        return [], "the Wi-Fi helper is not installed yet: run Software update"
    rc, out = _run(["sudo", "-n", HELPER, "scan"], 40)
    if rc != 0 and not out.strip():
        return [], "the scan failed"
    nets = parse_scan(out)
    if not nets:
        if "no wi-fi adapter" in out.lower() or "no adapter" in out.lower():
            return [], "no Wi-Fi adapter found"
        return [], "no network found" if rc == 0 else out.strip().splitlines()[-1][:120]
    return nets, ""


# --------------------------------------------------------------------------- #
# joining and forgetting
# --------------------------------------------------------------------------- #

_DEMO_JOIN = """import time, sys
print("PROGRESS -1 Joining {ssid}...", flush=True)
for i in range(1, 4):
    time.sleep(0.25)
    print("PROGRESS %d waiting for an address (%d s)" % (i * 25, i), flush=True)
print("connected" if {ok!r} else "no address: wrong password or out of range")
sys.exit(0 if {ok!r} else 2)
"""


def join_argv(ssid: str, password: str) -> list[str]:
    """The command a Job runs to join: the root helper, or a fake on a PC."""
    if config.DEMO or not sys.platform.startswith("linux"):
        ok = password != "wrong"
        if ok:
            _demo_joined["ssid"] = ssid
        return [sys.executable, "-c", _DEMO_JOIN.format(ssid=ssid.replace('"', "").replace("\\", ""), ok=ok)]
    return ["sudo", "-n", HELPER, "join", ssid, password]


def forget(ssid: str = "") -> tuple[bool, str]:
    if config.DEMO or not sys.platform.startswith("linux"):
        _demo_joined["ssid"] = ""
        return True, "Forgotten (demo)"
    rc, out = _run(["sudo", "-n", HELPER, "forget", ssid], 30)
    last = out.strip().splitlines()[-1][:160] if out.strip() else ""
    return rc == 0, last or ("Forgotten" if rc == 0 else "could not forget it")


JOIN_MESSAGES = {0: "Connected.", 2: "No connection: wrong password, or the network is out of range.",
                 3: "No Wi-Fi adapter found (a USB Wi-Fi stick needs its driver).",
                 4: "wpa_supplicant is missing: plug a cable in once and run Software update.",
                 130: "Stopped.", 143: "Stopped.", -1: "Could not join: see the lines above."}


if __name__ == "__main__":
    if "scan" in sys.argv:
        nets, why = scan()
        for n in nets:
            print(f"{n['signal']:3d} %  {'*' if n['secured'] else ' '}  {n['name']}")
        if why:
            print(why)
    else:
        print(describe(quick_status()))
