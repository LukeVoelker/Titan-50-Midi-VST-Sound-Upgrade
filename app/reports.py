"""
SoundJam - sharing crash reports and logs with the developer over the internet, without photos.

One-time connection (Settings → "Share reports with the developer", or `soundjam connect`): GitHub's device
login runs on the instrument (`gh auth login`), the panel shows an 8-character code, you type it on your phone
at github.com/login/device. The instrument then makes a *private* repository <you>/soundjam-reports on your
GitHub account, and every report is one text file in it (reports/2027-01-01_223412-crash.txt). Nothing else of
yours is touched; "Disconnect" logs the instrument out again.

Reports go out
  - by themselves after a crash: the app finds new crash evidence when it starts (the previous run died, the
    crash handler's record, a traceback or a bad exit in the log) and the crash handler sends one when the screen
    gives up - at most one automatic capture per 10 minutes;
  - on demand: Share in the crash report, Settings → Share reports, `soundjam share "what happened"`.

A report = the crash report + the System check + settings + the raw log of this boot (and the tail of the previous
boot) + the kernel log, with IP and MAC addresses and any password-looking value blanked. A report captured while
offline waits in the outbox and goes when the network is back (the app retries every 10 minutes).

Without GitHub (not connected yet, or the gh tool missing): "Share by link" uploads the same scrubbed report to a
public paste service and shows the address on the screen; the developer reads it from that address.

The developer reads the repository with:  git clone https://github.com/<you>/soundjam-reports
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import config

log = logging.getLogger("soundjam.reports")

REPO_NAME = "soundjam-reports"
REPORTS_DIR = config.CONFIG_DIR / "reports"
OUTBOX = REPORTS_DIR / "outbox"
SENT = REPORTS_DIR / "sent"
STATE_FILE = REPORTS_DIR / "state.json"
CONNECT_LOG = REPORTS_DIR / "connect.log"     # every line of the last connection attempt (what gh said)
# public paste services for "Share by link", tried in this order: curl command + how the address comes back
LINK_SERVICES = (
    ("litterbox (72 h)", ["curl", "-fsS", "--max-time", "90", "-F", "reqtype=fileupload", "-F", "time=72h", "-F", "fileToUpload=@{path}",
                          "https://litterbox.catbox.moe/resources/internals/api.php"]),
    ("0x0.st (30 days)", ["curl", "-fsS", "--max-time", "90", "-A", "SoundJam-reports/1.0", "-F", "file=@{path}", "https://0x0.st"]),
    ("paste.c-net.org", ["curl", "-fsS", "--max-time", "90", "--data-binary", "@{path}", "https://paste.c-net.org/"]),
)
AUTO_MARK = REPORTS_DIR / "auto-captured"      # when the last automatic capture was made (and what it saw)
AUTO_GAP_S = 600                              # at most one automatic capture per 10 minutes
KEEP_SENT = 30
MAX_REPORT_BYTES = 800_000                    # GitHub's contents API takes 1 MB per file; keep a margin for base64
PART_LIMIT = 900_000                          # every other part of a bundle (the raw journals) is cut to this, tail kept
CRASHINFO = "/usr/local/bin/soundjam-crashinfo"   # root helper: core dumps, apport texts, the whole journal
EXTRA_PROVIDERS: list = []                    # callables -> {title: text}; the app adds its engine log etc.
CRASH_RECORD = "/var/lib/soundjam/last-crash.txt"
FAKE_REMOTE = os.environ.get("SOUNDJAM_REPORTS_FAKE_REMOTE")   # tests / demo: 'upload' = copy into this folder

LINUX_LIKE = sys.platform.startswith('linux')
GH_ENV = {"GH_NO_UPDATE_NOTIFIER": "1", "GH_PROMPT_DISABLED": "1", "NO_COLOR": "1", "CLICOLOR": "0",
          "TERM": "dumb", "BROWSER": "true", "GIT_TERMINAL_PROMPT": "0"}

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_CODE = re.compile(r"code:?\s*([A-Z0-9]{4}-[A-Z0-9]{4})", re.I)


# --------------------------------------------------------------------------- #
# state
# --------------------------------------------------------------------------- #

def _dirs() -> None:
    for d in (REPORTS_DIR, OUTBOX, SENT):
        d.mkdir(parents=True, exist_ok=True)


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(st: dict) -> None:
    try:
        _dirs()
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, indent=1), encoding="utf-8")
        tmp.replace(STATE_FILE)
    except OSError as exc:
        log.warning("could not save the reports state: %s", exc)


def gh_path() -> str | None:
    return shutil.which("gh")


def status() -> dict:
    """What the Settings row and `soundjam reports` show. Reads the saved state only (no network)."""
    st = load_state()
    outbox = sorted(p.name for p in OUTBOX.iterdir() if p.is_dir() or p.suffix == ".txt") if OUTBOX.is_dir() else []
    connected = bool(st.get("login") and st.get("repo") and st.get("connected", True))
    return {"connected": connected, "login": st.get("login", ""), "repo": st.get("repo", ""),
            "url": f"https://github.com/{st['repo']}" if st.get("repo") else "",
            "last_shared": st.get("last_shared", ""), "last_path": st.get("last_path", ""),
            "last_error": st.get("last_error", ""), "outbox": outbox, "gh": bool(gh_path() or FAKE_REMOTE or config.DEMO),
            "last_link": st.get("last_link", ""), "last_link_at": st.get("last_link_at", ""), "last_link_full": st.get("last_link_full", ""),
            "connect_error": st.get("connect_error", "")}


def describe(st: dict | None = None, auto: bool = True) -> str:
    """One short line for the Settings row."""
    s = st or status()
    if not s["connected"]:
        if s.get("last_link") and s.get("last_link_at", "")[:10] == time.strftime("%Y-%m-%d"):
            return "link: " + s["last_link"].replace("https://", "")
        return "not connected · tap" if s["gh"] else "by link · no gh yet"
    bits = [s["login"]]
    if s["outbox"]:
        bits.append(f"{len(s['outbox'])} waiting")
    elif s["last_shared"]:
        bits.append("last " + (s["last_shared"][11:16] if s["last_shared"][:10] == time.strftime("%Y-%m-%d") else s["last_shared"][:10]))
    if not auto:
        bits.append("by hand only")
    return " · ".join(bits)


# --------------------------------------------------------------------------- #
# the text of a report
# --------------------------------------------------------------------------- #

def scrub(text: str) -> str:
    """Blank what has no business leaving the house: IPv4/IPv6 addresses (loopback stays), MAC addresses,
    password/psk/token values. Times like 22:28:35 are left alone."""
    text = re.sub(r"\b(?!127\.)(?!0\.0\.0\.0\b)\d{1,3}(?:\.\d{1,3}){3}\b", "x.x.x.x", text)
    text = re.sub(r"\b(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}\b", "xx:xx:xx:xx:xx:xx", text)

    def v6(m: re.Match) -> str:
        s = m.group(0)                                   # 22:28:35 and xwm.c:592: stay; fe80::1, 2001:db8:0:1:2:3 go
        return "x::x" if ("::" in s or s.count(":") >= 4) else s
    text = re.sub(r"(?<![\w:])[0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{0,4}){2,7}(?![\w:])", v6, text)
    text = re.sub(r"(?i)\b(password|passwd|psk|token|secret|api[_-]?key)(\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|\S+)", r"\1\2<hidden>", text)
    return text


def _journalctl(args: list[str], timeout: float = 12.0) -> str:
    """The raw journal, everything (no 'since the last Clear' mark): as the kiosk user, sudo -n as a fallback."""
    if not sys.platform.startswith("linux") or not shutil.which("journalctl"):
        return ""
    for argv in (["journalctl", *args], ["sudo", "-n", "journalctl", *args]):
        try:
            r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, errors="replace")
        except (OSError, subprocess.SubprocessError):
            continue
        if r.returncode == 0 and "No journal files" not in (r.stderr or ""):
            return r.stdout
    return ""


def _tail_chars(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[-limit:]
    return "… (older lines left out)\n" + cut[cut.find("\n") + 1:]


def _read(path: str | Path, limit: int = 20000) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")[:limit]
    except OSError:
        return ""


def _uptime() -> str:
    try:
        secs = float(Path("/proc/uptime").read_text().split()[0])
        return f"up {int(secs // 3600)} h {int(secs % 3600 // 60)} min"
    except (OSError, ValueError, IndexError):
        return ""


def pipewire_topology(dump_text: str) -> str:
    """From pw-dump's JSON: every node with its rate, block size, requested latency, process latency and driver
    role, then every active link as 'from -> to'. Where a second of delay or a dropout hides, this shows it."""
    try:
        objects = json.loads(dump_text or "[]")
    except ValueError as exc:
        return f"pw-dump unreadable: {exc}"
    nodes: dict[int, dict] = {}
    ports: dict[int, tuple[int, str]] = {}
    links: list[tuple[int, int, str]] = []
    for o in objects:
        t = o.get("type", "")
        info = o.get("info") or {}
        props = info.get("props") or {}
        if t.endswith("Interface:Node"):
            params = info.get("params") or {}
            pl = (params.get("ProcessLatency") or [{}])[0] if isinstance(params.get("ProcessLatency"), list) else {}
            nodes[o["id"]] = {
                "name": props.get("node.name") or props.get("node.description") or f"node {o['id']}",
                "app": props.get("application.name") or props.get("application.process.binary") or "",
                "rate": props.get("node.rate") or props.get("audio.rate") or "", "latency": props.get("node.latency") or "",
                "driver": bool(props.get("node.driver")), "state": info.get("state", ""),
                "media": props.get("media.class") or "", "period": props.get("api.alsa.period-size") or "",
                "headroom": props.get("api.alsa.headroom") or "",
                "process_latency": (f"{pl.get('quantum')} frames" if pl.get("quantum") else (f"{int(pl.get('ns', 0)) / 1e6:.1f} ms" if pl.get("ns") else "")),
            }
        elif t.endswith("Interface:Port"):
            ports[o["id"]] = (int(props.get("node.id", -1)), props.get("port.name") or str(o["id"]))
        elif t.endswith("Interface:Link"):
            links.append((int(info.get("output-node-id", -1)), int(info.get("input-node-id", -1)), info.get("state", "")))
    out = []
    for nid, n in sorted(nodes.items()):
        if not n["media"] and not n["app"]:
            continue
        bits = [f"[{nid}] {n['name']}"]
        if n["app"] and n["app"] not in n["name"]:
            bits.append(f"({n['app']})")
        bits.append(n["media"])
        if n["rate"]:
            bits.append(f"rate {n['rate']}")
        if n["latency"]:
            bits.append(f"asks {n['latency']}")
        if n["process_latency"]:
            bits.append(f"process latency {n['process_latency']}")
        if n["period"]:
            bits.append(f"period {n['period']}" + (f"+{n['headroom']} headroom" if n["headroom"] else ""))
        if n["driver"]:
            bits.append("DRIVER")
        bits.append(n["state"])
        out.append("  ".join(str(b) for b in bits if b))
    seen = set()
    for a, b, st in links:
        key = (a, b)
        if key in seen:
            continue
        seen.add(key)
        na = nodes.get(a, {}).get("name", a)
        nb = nodes.get(b, {}).get("name", b)
        out.append(f"link: {na} -> {nb}" + (f" ({st})" if st and st != "active" else ""))
    return "\n".join(out) if out else "no nodes"


def build(settings: dict | None = None, kind: str = "manual", note: str = "", why: str = "") -> str:
    """The whole report as one text. Takes a few seconds (the System check runs its probes)."""
    import health
    settings = settings if settings is not None else config.load_settings()
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        import updates
        version = updates.version_string()
    except Exception:  # noqa: BLE001
        version = "?"
    try:
        import socket
        host = socket.gethostname()
    except OSError:
        host = "?"
    head = [f"SoundJam report  {stamp}  kind: {kind}  {version}  host {host}  {_uptime()}".rstrip(),
            f"sent by: {'the instrument itself' if kind.startswith('crash') else 'a tap on Share'}"]
    if note:
        head.append(f"note from the player: {note}")
    if why:
        head.append(f"why now: {why}")
    parts: list[str] = ["\n".join(head)]

    def section(title: str, body: str, empty: str = "not available here") -> None:
        parts.append(f"\n\n==== {title} ====\n" + (body.rstrip("\n") if body.strip() else "   " + empty))

    try:
        section("Crash report (what the panel shows)", health.crash_report(settings))
    except Exception as exc:  # noqa: BLE001
        section("Crash report (what the panel shows)", f"could not build it: {exc!r}")
    try:
        checks = health.run_checks({"settings": settings})
        section("System check", health.report_text(checks))
    except Exception as exc:  # noqa: BLE001
        section("System check", f"could not run it: {exc!r}")
    section("settings.json", _read(config.SETTINGS_FILE, 12000), "no settings file yet")
    section("kiosk.conf / VERSION / backend", "\n".join(x for x in (
        _read("/etc/soundjam/kiosk.conf", 3000), "VERSION: " + _read(config.APP_DIR.parent / "VERSION", 200).strip(),
        "DISPLAY=" + os.environ.get("DISPLAY", "") + "  WAYLAND_DISPLAY=" + os.environ.get("WAYLAND_DISPLAY", ""),
        "crash handler's record:\n" + _read(CRASH_RECORD, 6000)) if x.strip()))
    section("Log: this boot (app, kiosk, compositor; newest last)",
            _tail_chars(_journalctl(["-b", "-t", "soundjam-kiosk", "-u", "soundjam-kiosk.service", "-u", "soundjam-kiosk-failed.service",
                                     "--no-pager", "-o", "short-iso", "-n", "1200"]), 380_000))
    section("Log: previous boot (tail)",
            _tail_chars(_journalctl(["-b", "-1", "-t", "soundjam-kiosk", "-u", "soundjam-kiosk.service", "--no-pager", "-o", "short-iso", "-n", "300"]), 80_000),
            "none (first boot, or the journal does not keep old boots)")
    section("Kernel log: USB, audio, display (tail)", _tail_chars(_journalctl(["-k", "-b", "--no-pager", "-o", "short-iso", "-n", "120"]), 30_000))
    if LINUX_LIKE and not config.DEMO:
        section("Rebuilt Cage (plugin windows): stamp, which cage runs, Xwayland, wlroots headers, build log",
                "\n".join(x for x in (
                    "stamp: " + (_read("/usr/local/share/soundjam/cage.version", 200).strip() or "none"),
                    "cage: " + (shutil.which("cage") or "not found") + "   DISPLAY=" + os.environ.get("DISPLAY", "(unset)"),
                    "Xwayland: " + (shutil.which("Xwayland") or "not on PATH") + "   diverted: " + _cmd(["dpkg-divert", "--list", "/usr/bin/Xwayland"], 6).strip(),
                    "wlroots: " + (_cmd(["pkg-config", "--modversion", "wlroots-0.19"], 6).strip() or "no 0.19 headers")
                    + "   meson: " + (shutil.which("meson") or "none") + "   ninja: " + (shutil.which("ninja") or "none"),
                    "--- cage-build.log (tail) ---", _tail_chars(_read("/var/cache/soundjam/cage-build.log", 200_000), 12_000) or "(no build log)",
                    "--- cage-apt.log (tail) ---", _tail_chars(_read("/var/cache/soundjam/cage-apt.log", 100_000), 4_000) or "(none)") if x))
    # what the player did last: every page, tab and preset tap is logged as "ui: ..."
    app_log = _journalctl(["-b", "-t", "soundjam-kiosk", "--no-pager", "-o", "short-iso", "-n", "3000"])
    taps = [ln for ln in app_log.splitlines() if " ui: " in ln][-60:]
    section("Last taps: pages, tabs, presets (oldest first)", "\n".join(taps), "none logged yet (an older build?)")
    for provider in list(EXTRA_PROVIDERS):
        try:
            for title, body in (provider() or {}).items():
                section(title, str(body)[:60_000])
        except Exception as exc:  # noqa: BLE001
            section("extra", f"provider failed: {exc!r}")
    if LINUX_LIKE and not config.DEMO:
        section("Crash leftovers: core dumps, apport files (root helper)", _cmd(["sudo", "-n", CRASHINFO, "dumps"], 40) if os.path.exists(CRASHINFO)
                else "helper not installed yet (soundjam update installs it)")
        section("Audio: wpctl status", _cmd(["wpctl", "status"], 10))
        try:
            import pipewire as _pw
            section("Audio: outputs, their routes and jack sense (pw-dump devices)", _pw.routes_text(_pw.dump()))
        except Exception as exc:  # noqa: BLE001
            section("Audio: outputs, their routes and jack sense", f"not available: {exc}")
        section("Audio: mixer controls of the NUC's cards (amixer)", "\n".join(
            f"--- card {c} ---\n" + _cmd(["amixer", "-c", str(c), "scontents"], 6) for c in range(0, 3)))
        section("PipeWire: forced settings (pw-metadata)", _cmd(["pw-metadata", "-n", "settings", "0"], 6))
        section("PipeWire: nodes, block sizes, latencies, links (pw-dump)", pipewire_topology(_cmd(["pw-dump"], 15)))
        section("PipeWire: load per node (pw-top: QUANT = block, BUSY = time per block, B/Q over 1 = too slow, ERR = dropouts)",
                _cmd(["pw-top", "-b", "-n", "3"], 12))
        section("Engine processes: threads, priority (NI / CLS / RTPRIO) and CPU",
                _cmd(["ps", "-L", "-o", "pid,tid,ni,cls,rtprio,pcpu,comm", "-C", "carla-single,carla-rack,fluidsynth,sfizz_jack,drumgizmo"], 6))
        if (Path.home() / ".lv2" / "TONE3000.lv2").exists() and shutil.which("lv2info"):
            section("TONE3000 plugin: ports and parameters (lv2info)",
                    _tail_chars(_cmd(["lv2info", "https://www.tone3000.com/plugin"], 25), 16_000))
        section("Threads: class FF/RR = realtime (the samplers' audio threads must be), by CPU",
                _cmd(["ps", "-eLo", "pid,tid,cls,rtprio,ni,pcpu,psr,comm", "--sort=-pcpu"], 8)[:20_000])
        section("CPU: model, cores, clock now, load", "\n".join(x for x in (
            _cmd(["sh", "-c", "lscpu | grep -E 'Model name|^CPU\\(s\\)|Thread|MHz|Core'"], 6),
            _cmd(["sh", "-c", "cat /sys/devices/system/cpu/cpu*/cpufreq/scaling_cur_freq 2>/dev/null | tr '\\n' ' '"], 4),
            "load: " + _read("/proc/loadavg", 100).strip(),
            _cmd(["sh", "-c", "cat /sys/class/thermal/thermal_zone*/temp 2>/dev/null | tr '\\n' ' '"], 4)) if x.strip()))
        section("ALSA: cards, MIDI ports, sequencer clients", "\n".join(x for x in (
            _cmd(["aplay", "-l"], 6), _cmd(["arecord", "-l"], 6), _cmd(["amidi", "-l"], 6), _read("/proc/asound/seq/clients", 12_000)) if x.strip()))
        section("USB: lsusb -t / lsusb", _cmd(["lsusb", "-t"], 6) + "\n" + _cmd(["lsusb"], 6))
        section("Processes (by CPU)", _cmd(["ps", "-eo", "pid,ppid,user,%cpu,%mem,etime,comm,args", "--sort=-%cpu"], 8)[:30_000])
        section("Services", "\n".join(x for x in (_cmd(["systemctl", "status", "soundjam-kiosk.service", "--no-pager", "-l", "-n", "0"], 8),
                                               _cmd(["systemctl", "--failed", "--no-pager"], 8),
                                               _cmd(["systemctl", "--user", "status", "pipewire", "wireplumber", "--no-pager", "-n", "0"], 8)) if x.strip()))
        section("Memory, disk, uptime", "\n".join(x for x in (_cmd(["free", "-m"], 5), _cmd(["df", "-h", "/", "/home"], 5), _cmd(["uptime"], 5),
                                                      "disks (ROTA 1 = spinning):\n" + _cmd(["lsblk", "-o", "NAME,ROTA,TRAN,MODEL,SIZE,TYPE,MOUNTPOINTS"], 6)) if x.strip()))
        section("Display connectors (sysfs)", _cmd(["sh", "-c", "for s in /sys/class/drm/card*-*/status; do echo \"$s: $(cat $s) $(cat $(dirname $s)/enabled 2>/dev/null)\"; done"], 5))
        section("Environment of the app (display, session)", "\n".join(f"{k}={os.environ.get(k, '')}" for k in (
            "XDG_SESSION_TYPE", "WAYLAND_DISPLAY", "DISPLAY", "QT_QPA_PLATFORM", "QT_LOGGING_RULES", "NOTIFY_SOCKET", "WATCHDOG_USEC",
            "SOUNDJAM_KIOSK", "XDG_RUNTIME_DIR", "PATH")))
    text = scrub("".join(parts)) + "\n"
    if len(text.encode("utf-8")) > MAX_REPORT_BYTES:
        text = text.encode("utf-8")[:MAX_REPORT_BYTES].decode("utf-8", "ignore") + "\n… (cut: the report was over the size limit)\n"
    return text


# --------------------------------------------------------------------------- #
# capture (local) and upload (GitHub)
# --------------------------------------------------------------------------- #

def report_name(kind: str, when: float | None = None) -> str:
    kind = re.sub(r"[^a-z0-9-]+", "-", kind.lower()).strip("-") or "report"
    return time.strftime("%Y-%m-%d_%H%M%S", time.localtime(when)) + f"-{kind}.txt"


def _cmd(argv: list[str], timeout: float = 8.0) -> str:
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, errors="replace")
        return (r.stdout or "") + (("\n" + r.stderr.strip()) if r.returncode != 0 and r.stderr.strip() else "")
    except (OSError, subprocess.SubprocessError) as exc:
        return f"({argv[0]}: {exc})"


def _whole_journal(args: list[str], helper_word: str, limit: int) -> str:
    """The raw journal as the kiosk user (journal group), or through the root helper when that gives nothing."""
    text = _journalctl(args, timeout=30)
    if not text.strip() and LINUX_LIKE and not config.DEMO and os.path.exists(CRASHINFO):
        text = _cmd(["sudo", "-n", CRASHINFO, helper_word], 40)
    return _tail_chars(text, limit)


def build_parts(settings: dict | None = None, kind: str = "manual", note: str = "", why: str = "") -> list[tuple[str, str]]:
    """Everything: the report (what the panel shows, the System check, the state of audio / MIDI / USB / processes,
    core dumps, the last taps) plus the raw journals as their own files, each cut to what one GitHub file takes."""
    parts = [("report.txt", build(settings, kind, note, why))]
    if LINUX_LIKE and not config.DEMO:
        parts.append(("journal-boot.txt", _whole_journal(["-b", "--no-pager", "-o", "short-iso", "-n", "8000"], "journal", PART_LIMIT)))
        parts.append(("journal-prev.txt", _whole_journal(["-b", "-1", "--no-pager", "-o", "short-iso", "-n", "4000"], "journal-prev", PART_LIMIT // 2)))
        parts.append(("kernel.txt", _whole_journal(["-k", "-b", "--no-pager", "-o", "short-iso", "-n", "1500"], "kernel", PART_LIMIT // 3)))
        parts.append(("user-journal.txt", _tail_chars(_journalctl(["--user", "-b", "--no-pager", "-o", "short-iso", "-n", "3000"], timeout=20), PART_LIMIT // 2)))
        try:                                                   # the rigs saved from the plugin window: how this build
            states = sorted(config.CARLA_STATE_DIR.glob("*/*.carxs"), key=lambda p: p.stat().st_mtime, reverse=True)   # keeps its state
        except OSError:
            states = []
        budget = 6_000_000
        for p in states[:6]:
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if "SoundJam-generated" in text[:600] or "tone3000" not in text[:4000].lower() or len(text) > budget:
                continue
            parts.append((f"state-{p.parent.name}-{p.name}", text))
            budget -= len(text)
        kits = _read(config.KITS_FILE, 200_000)
        if kits:
            parts.append(("kits.json", kits))
    return [(name, scrub(text) if name != "report.txt" else text) for name, text in parts if text.strip()]


def capture(settings: dict | None = None, kind: str = "manual", note: str = "", why: str = "") -> Path:
    """Write a report bundle into the outbox (the freshest logs, now): a folder with report.txt and the raw
    journals - sent by flush(), which keeps the folder name under reports/ in the repository."""
    _dirs()
    parts = build_parts(settings, kind, note, why)
    folder = OUTBOX / report_name(kind)[:-4]
    n = 1
    while folder.exists():
        n += 1
        folder = OUTBOX / (report_name(kind)[:-4] + f"-{n}")
    folder.mkdir(parents=True)
    total = 0
    for name, text in parts:
        (folder / name).write_text(text, encoding="utf-8")
        total += len(text)
    log.info("report captured: %s (%d files, %d KB)", folder.name, len(parts), total // 1024)
    return folder


def _gh(args: list[str], timeout: float = 60.0, input_text: str | None = None) -> tuple[int, str, str]:
    gh = gh_path()
    if not gh:
        return 127, "", "gh is not installed"
    env = dict(os.environ, **GH_ENV)
    try:
        r = subprocess.run([gh, *args], capture_output=True, text=True, timeout=timeout, env=env,
                           input=input_text, errors="replace")
    except subprocess.TimeoutExpired:
        return 124, "", "timed out (no network?)"
    except OSError as exc:
        return 126, "", str(exc)
    return r.returncode, r.stdout, r.stderr


def classify_error(text: str) -> str:
    """'offline' | 'auth' | 'missing' | 'exists' | 'other' from gh's complaint."""
    t = (text or "").lower()
    if re.search(r"could not resolve|no such host|dial tcp|network is unreachable|connection refused|tls handshake|timed out|"
                 r"temporary failure|i/o timeout|error connecting|no route to host", t):
        return "offline"
    if re.search(r"http 401|bad credentials|not logged in|authentication|gh auth login|token", t):
        return "auth"
    if "http 404" in t or "not found" in t:
        return "missing"
    if "http 422" in t and "sha" in t:
        return "exists"
    return "other"


def _upload(path: Path, st: dict, rel: str | None = None) -> tuple[bool, str]:
    """One file → reports/<rel> in the private repo (rel = '<folder>/<file>', or the file's name). Returns
    (ok, url or reason)."""
    rel = rel or path.name
    if FAKE_REMOTE:
        dest = Path(FAKE_REMOTE) / rel
        if not Path(FAKE_REMOTE).is_dir():
            return False, "offline (fake remote missing)"
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, dest)
        return True, f"fake://{REPO_NAME}/reports/{rel}"
    repo = st.get("repo") or ""
    if not repo:
        return False, "not connected"
    body = {"message": f"SoundJam report {rel}",
            "content": base64.b64encode(path.read_bytes()).decode("ascii")}
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
        json.dump(body, f)
        tmp = f.name
    try:
        rc, out, err = _gh(["api", "-X", "PUT", f"repos/{repo}/contents/reports/{rel}", "--input", tmp,
                            "--jq", ".content.html_url"], timeout=180)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    if rc == 0:
        return True, out.strip() or f"https://github.com/{repo}/blob/main/reports/{rel}"
    return False, (err or out).strip()[:300] or f"gh exited with {rc}"


def _bundle_files(item: Path) -> list[tuple[Path, str]]:
    """(file, path under reports/) for a bundle folder, or for a single report file of an older build."""
    if item.is_dir():
        files = sorted(item.iterdir())
        files.sort(key=lambda p: (p.name != "report.txt", p.name))     # the report first
        return [(p, f"{item.name}/{p.name}") for p in files if p.is_file()]
    return [(item, item.name)]


def _upload_bundle(item: Path, st: dict) -> tuple[bool, str]:
    """Every file of the bundle; a file that is already there (a retry) counts as sent."""
    url = ""
    for p, rel in _bundle_files(item):
        ok, info = _upload(p, st, rel)
        if not ok and classify_error(info) != "exists":
            return False, info
        if rel.endswith("report.txt") or not url:
            url = info if ok else url
    return True, url or f"reports/{item.name}"


def flush(limit: int = 6) -> tuple[list[str], str]:
    """Send what waits in the outbox, oldest first; stop at the first failure (offline stays offline).
    Returns (names sent, error text or '')."""
    _dirs()
    st = load_state()
    if not (st.get("login") and st.get("repo")) and not FAKE_REMOTE:
        return [], "not connected"
    sent: list[str] = []
    error = ""
    lock = None
    if sys.platform.startswith("linux"):
        try:
            import fcntl
            lock = open(REPORTS_DIR / ".lock", "w")
            fcntl.flock(lock, fcntl.LOCK_EX)
        except (OSError, ImportError):
            lock = None
    def done(p: Path, info: str) -> None:
        target = SENT / p.name
        if target.exists():
            shutil.rmtree(target, ignore_errors=True) if target.is_dir() else target.unlink()
        shutil.move(str(p), str(target))
        sent.append(p.name)
        st.update(last_shared=time.strftime("%Y-%m-%d %H:%M:%S"), last_path=f"reports/{p.name}" + ("/" if target.is_dir() else ""),
                  last_url=info, last_error="", connected=True)
        log.info("report shared: %s", info)

    try:
        for p in sorted(x for x in OUTBOX.iterdir() if x.is_dir() or x.suffix == ".txt")[:limit]:
            ok, info = _upload_bundle(p, st)
            if ok:
                done(p, info)
                continue
            kind = classify_error(info)
            if kind == "missing":                       # the repository is gone: make it again, try once more
                made, why = ensure_repo(st)
                if made:
                    ok, info = _upload_bundle(p, st)
                    if ok:
                        done(p, info)
                        continue
                    kind = classify_error(info)
                else:
                    info = why
            if kind == "auth":
                st["connected"] = False
                error = "GitHub login expired or revoked: connect again (Settings → Share reports)"
            elif kind == "offline":
                error = "offline: the report waits and goes when the network is back"
            else:
                error = info
            st["last_error"] = error
            log.warning("report not shared (%s): %s", kind, info)
            break
        save_state(st)
    finally:
        if lock is not None:
            lock.close()
    for old in sorted(SENT.iterdir())[:-KEEP_SENT]:
        try:
            shutil.rmtree(old) if old.is_dir() else old.unlink()
        except OSError:
            pass
    return sent, error


def upload_link(path: Path) -> tuple[bool, str]:
    """The report to a public paste service (the first of LINK_SERVICES that answers). Returns (ok, address or why)."""
    if FAKE_REMOTE:
        dest = Path(FAKE_REMOTE)
        if not dest.is_dir():
            return False, "offline (fake remote missing)"
        shutil.copy2(path, dest / ("link-" + path.name))
        return True, f"https://fake.link/{path.name}"
    if not shutil.which("curl"):
        return False, "curl is not installed"
    last = ""
    for name, argv in LINK_SERVICES:
        cmd = [a.replace("{path}", str(path)) for a in argv]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=120, errors="replace")
        except (OSError, subprocess.SubprocessError) as exc:
            last = f"{name}: {exc}"
            continue
        url = next((w for w in (r.stdout or "").split() if w.startswith("https://") or w.startswith("http://")), "")
        if r.returncode == 0 and url:
            return True, url.strip()
        last = f"{name}: {(r.stderr or r.stdout).strip()[:120] or 'no address came back'}"
        log.info("share by link: %s", last)
    return False, last or "no paste service answered"


def share_link(settings: dict | None = None, kind: str = "manual", note: str = "") -> tuple[bool, str]:
    """Capture now and put the report on a public paste service: for the first report, before GitHub is connected,
    or when the gh tool is missing. The address goes on the screen and into the state for the Settings row."""
    try:
        folder = capture(settings, kind, note, "shared by link")
    except Exception as exc:  # noqa: BLE001
        log.exception("could not capture a report")
        return False, f"Could not write the report: {exc}"
    ok, info = upload_link(folder / "report.txt")
    st = load_state()
    if not ok:
        st["last_error"] = "link: " + info
        save_state(st)
        return False, f"Saved in the outbox, no link: {info} (" + ("offline?" if classify_error(info) == "offline" else "try again later") + ")"
    # the raw journals as a second address (one file, the report's name first inside)
    full = folder / "full-log.txt"
    extra = [p for p in sorted(folder.iterdir()) if p.name not in ("report.txt", "full-log.txt")]
    info2 = ""
    if extra:
        with full.open("w", encoding="utf-8") as f:
            for p in extra:
                f.write(f"\n\n######## {p.name} ########\n")
                f.write(p.read_text(encoding="utf-8", errors="replace"))
        ok2, info2 = upload_link(full)
        if not ok2:
            info2 = ""
    _dirs()
    target = SENT / folder.name
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)
    shutil.move(str(folder), str(target))
    st.update(last_link=info, last_link_full=info2, last_link_at=time.strftime("%Y-%m-%d %H:%M:%S"), last_error="")
    save_state(st)
    log.info("report shared by link: %s %s", info, info2)
    return True, f"Shared by link: {info}" + (f"  and the full log: {info2}" if info2 else "") + "  - tell the developer"


def send(settings: dict | None = None, kind: str = "manual", note: str = "", why: str = "") -> tuple[bool, str]:
    """Capture now and send (plus anything older in the outbox). Returns (ok, one line for the screen)."""
    st = status()
    if not st["connected"] and not FAKE_REMOTE:
        return False, "Not connected: Settings → Share reports with the developer (a one-time code on your phone)"
    try:
        p = capture(settings, kind, note, why)
    except Exception as exc:  # noqa: BLE001
        log.exception("could not capture a report")
        return False, f"Could not write the report: {exc}"
    sent, error = flush()
    if p.name in sent:
        more = f" (+{len(sent) - 1} older)" if len(sent) > 1 else ""
        n = len(_bundle_files(SENT / p.name)) if (SENT / p.name).exists() else 0
        return True, f"Shared as reports/{p.name}/ ({n} files){more}"
    return False, f"Saved, not sent yet - {error}" if error else "Saved, not sent yet"


# --------------------------------------------------------------------------- #
# automatic reports after a crash
# --------------------------------------------------------------------------- #

def _auto_mark() -> tuple[float, str]:
    try:
        raw = AUTO_MARK.read_text(encoding="utf-8").strip().split("\n", 1)
        return float(raw[0]), (raw[1] if len(raw) > 1 else "")
    except (OSError, ValueError):
        return 0.0, ""


def mark_auto(why: str = "") -> None:
    try:
        _dirs()
        AUTO_MARK.write_text(f"{time.time():.0f}\n{why}", encoding="utf-8")
    except OSError:
        pass


def crash_evidence(since: float, unclean_start: bool = False, record: str | None = None, journal: str | None = None) -> str:
    """What says that something crashed after `since` (epoch seconds): the crash handler's record, a traceback or a
    bad exit of the screen in this boot's log, the app's own run marker. '' when nothing did."""
    hits: list[str] = []
    rec = record if record is not None else _read(CRASH_RECORD, 4000)
    if rec:
        when = next((ln[6:].strip() for ln in rec.splitlines() if ln.startswith("when: ")), "")
        try:
            t = time.mktime(time.strptime(when, "%Y-%m-%d %H:%M:%S")) if when else 0.0
        except ValueError:
            t = 0.0
        if t > since:
            what = next((ln[6:].strip() for ln in rec.splitlines() if ln.startswith("what: ")), "the screen gave up")
            hits.append(f"crash handler {when}: {what[:120]}")
    if journal is None and sys.platform.startswith("linux"):
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(since)) if since > 0 else None
        args = ["-b", "-t", "soundjam-kiosk", "-u", "soundjam-kiosk.service", "--no-pager", "-o", "short-iso", "-n", "1500"]
        journal = _journalctl(["--since", stamp, *args] if stamp else args)
    for ln in (journal or "").splitlines():
        if "Traceback (most recent call last)" in ln:
            hits.append("a Python traceback in the log " + (ln[:16] if ln[:4].isdigit() else ""))
            break
    for ln in reversed((journal or "").splitlines()):
        if "Watchdog timeout" in ln:
            hits.append("the screen froze: systemd's watchdog restarted it " + (ln[:16] if ln[:4].isdigit() else ""))
            break
        if "Main process exited" in ln and not re.search(r"status=0/SUCCESS|status=15/TERM|status=143|code=killed, status=15", ln):
            hits.append("the screen exited badly: " + re.sub(r"^.*?\]: ", "", ln)[:110])
            break
        if re.search(r"Assertion|Segmentation fault|core dumped|Aborted \(core", ln):
            hits.append("a program died hard: " + re.sub(r"^.*?\]: ", "", ln)[:110])
            break
    if unclean_start and not hits:
        hits.append("the previous run of the app did not end cleanly")
    return "; ".join(hits)


def auto_capture_due(unclean_start: bool = False, now: float | None = None) -> tuple[bool, str]:
    """Should the app capture a crash report by itself now? Not within 10 minutes of the last automatic one."""
    now = time.time() if now is None else now
    last, _why = _auto_mark()
    if now - last < AUTO_GAP_S:
        return False, ""
    since = last if last > 0 else now - 48 * 3600
    why = crash_evidence(since, unclean_start)
    return bool(why), why


def auto_send(settings: dict | None = None, unclean_start: bool = False, kind: str = "crash", force: bool = False) -> tuple[bool, str]:
    """The automatic path: capture when a crash is in evidence (or `force`, the crash handler's case), then flush.
    Also flushes an older outbox even when nothing new happened."""
    if force:
        why = crash_evidence(0, unclean_start) or "the crash handler ran"
        due = True
    else:
        due, why = auto_capture_due(unclean_start)
    if due:
        mark_auto(why)
        return send(settings, kind, "", why)
    sent, error = flush()
    if sent:
        return True, f"Shared {len(sent)} waiting report{'s' if len(sent) != 1 else ''}"
    return False, error


# --------------------------------------------------------------------------- #
# connecting: GitHub's device login, the private repository
# --------------------------------------------------------------------------- #

def parse_device_code(line: str) -> str | None:
    m = _CODE.search(_ANSI.sub("", line))
    return m.group(1).upper() if m else None


def logged_in() -> bool:
    if config.DEMO and not gh_path():
        return bool(load_state().get("login"))
    rc, _o, _e = _gh(["auth", "status", "-h", "github.com"], timeout=20)
    return rc == 0


def ensure_repo(st: dict) -> tuple[bool, str]:
    """The private repository exists (made here when it does not). Fills st['repo']."""
    if FAKE_REMOTE or (config.DEMO and not gh_path()):
        st.setdefault("repo", f"{st.get('login', 'demo')}/{REPO_NAME}")
        return True, ""
    login = st.get("login") or ""
    if not login:
        rc, out, err = _gh(["api", "user", "--jq", ".login"], timeout=30)
        if rc != 0:
            return False, (err or out).strip()[:200]
        login = out.strip()
        st["login"] = login
    repo = f"{login}/{REPO_NAME}"
    rc, _o, _e = _gh(["repo", "view", repo, "--json", "name"], timeout=30)
    if rc != 0:
        rc, out, err = _gh(["repo", "create", REPO_NAME, "--private", "--description",
                            "SoundJam crash reports and logs (made by the instrument)"], timeout=60)
        if rc != 0 and "already exists" not in (err + out).lower():
            return False, (err or out).strip()[:200]
    st["repo"] = repo
    return True, ""


def online(host: str = "github.com") -> bool:
    if not LINUX_LIKE:
        return True
    try:
        r = subprocess.run(["getent", "hosts", host], capture_output=True, timeout=6)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return True


def connect(progress=print) -> tuple[bool, str]:
    """Run the device login when needed, then make sure the repository exists; `progress` gets every line for the
    screen (PROGRESS lines carry the code). Blocks until done (the code is good for about 15 minutes).
    Returns (ok, reason): reason is 'connected', 'gh-missing', 'offline', 'login-failed' or 'repo-failed'; every line
    is also kept in connect.log and the failure in the state, for the System check and the crash report."""
    st = load_state()
    lines: list[str] = []
    emit = progress

    def say(text: str) -> None:
        lines.append(text)
        emit(text)

    def finish(ok: bool, reason: str) -> tuple[bool, str]:
        try:
            _dirs()
            CONNECT_LOG.write_text(time.strftime("%Y-%m-%d %H:%M:%S") + f"  {reason}\n" + "\n".join(lines) + "\n", encoding="utf-8")
        except OSError:
            pass
        st2 = load_state()
        st2["connect_error"] = "" if ok else (reason + ": " + next((ln for ln in reversed(lines) if not ln.startswith("PROGRESS")), "")[:160])
        save_state(st2)
        return ok, reason

    progress = say                                     # every line goes to the transcript too
    if config.DEMO and not gh_path():
        progress("PROGRESS -1 Code DEMO-1234 · type it at github.com/login/device")
        progress("On your phone or PC open:   github.com/login/device")
        progress("and type this code:          DEMO-1234")
        time.sleep(0.6)
        st.update(login="demo", repo=f"demo/{REPO_NAME}", connected=True, connected_at=time.strftime("%Y-%m-%d %H:%M:%S"))
        save_state(st)
        progress("Connected (demo). Reports go to https://github.com/demo/soundjam-reports")
        return finish(True, "connected")
    gh = gh_path()
    if not gh:
        progress("The GitHub tool (gh) is not installed on this instrument yet.")
        progress("Software update installs it (the newest setup adds GitHub's own package source when Ubuntu has none).")
        progress("Until then: Share by link puts the report on a public paste service and shows the address.")
        return finish(False, "gh-missing")
    if not online():
        progress("No internet connection right now (github.com does not resolve): Settings → Wi-Fi, or a cable.")
        return finish(False, "offline")
    rc, out, _err = _gh(["--version"], timeout=15)
    progress(f"gh: {(out.splitlines() or ['?'])[0]}")
    if not logged_in():
        progress("PROGRESS -1 Asking GitHub for a code…")
        env = dict(os.environ, **GH_ENV)
        try:
            proc = subprocess.Popen([gh, "auth", "login", "--hostname", "github.com", "--git-protocol", "https", "--web",
                                     "--skip-ssh-key", "--insecure-storage"],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, errors="replace", env=env, bufsize=1)
        except OSError as exc:
            progress(f"could not start gh: {exc}")
            return finish(False, "login-failed")
        code = None
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = _ANSI.sub("", raw).rstrip()
            if not line.strip():
                continue
            c = parse_device_code(line)
            if c and not code:
                code = c
                progress(f"PROGRESS -1 Code {code} · type it at github.com/login/device")
                progress("On your phone or PC open:   github.com/login/device")
                progress(f"and type this code:          {code}")
                progress("Then press Continue / Authorize on that page. Waiting here (up to 15 minutes)…")
                continue
            if "Press Enter" in line or "copy your one-time code" in line:
                continue
            progress(line)
        proc.wait()
        if proc.returncode != 0:
            if code:
                progress("GitHub did not complete the login: the code ran out (15 minutes) or the page was not confirmed. "
                         "Try again, or use Share by link.")
            else:
                progress("gh could not even get a code from GitHub (its lines are above: network? an old gh?). "
                         "Share by link works without it.")
            return finish(False, "login-failed")
        if not logged_in():
            progress("gh says the login did not stick. Try again.")
            return finish(False, "login-failed")
    progress("PROGRESS -1 Logged in · making the private reports repository…")
    rc, out, err = _gh(["api", "user", "--jq", ".login"], timeout=30)
    if rc != 0:
        progress("Logged in, but GitHub did not answer who you are: " + (err or out).strip()[:160])
        return finish(False, "repo-failed")
    st["login"] = out.strip()
    ok, why = ensure_repo(st)
    if not ok:
        progress("Could not make the repository: " + why)
        return finish(False, "repo-failed")
    st.update(connected=True, connected_at=time.strftime("%Y-%m-%d %H:%M:%S"), last_error="")
    save_state(st)
    progress(f"Connected as {st['login']}. Reports go to https://github.com/{st['repo']} (private).")
    progress("Tell the developer that address once; from now on crashes arrive there by themselves.")
    return finish(True, "connected")


def disconnect() -> str:
    st = load_state()
    if gh_path():
        _gh(["auth", "logout", "-h", "github.com"], timeout=20, input_text="y\n")
    st.update(connected=False, login="", repo="")
    save_state(st)
    return "Disconnected: the instrument is logged out of GitHub (the repository stays on your account)"


# --------------------------------------------------------------------------- #
# command line: soundjam share / connect / reports
# --------------------------------------------------------------------------- #

def _main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    cmd = argv[0] if argv else "status"
    if cmd == "status":
        s = status()
        print(f"connected: {'yes, as ' + s['login'] if s['connected'] else 'no'}"
              + (f"\nrepository: {s['url']}" if s["url"] else "")
              + (f"\nlast link: {s['last_link']} ({s['last_link_at']})" if s["last_link"] else "")
              + (f"\nfull log link: {s['last_link_full']}" if s.get("last_link_full") else "")
              + (f"\nlast connection attempt: {s['connect_error']}" if s["connect_error"] else "")
              + (f"\nlast shared: {s['last_shared']}  {s['last_path']}" if s["last_shared"] else "")
              + (f"\nwaiting in the outbox: {', '.join(s['outbox'])}" if s["outbox"] else "")
              + (f"\nlast error: {s['last_error']}" if s["last_error"] else ""))
        return 0
    if cmd == "connect":
        ok, why = connect(lambda line: print(line, flush=True))
        return 0 if ok else {"gh-missing": 5, "offline": 6}.get(why, 1)
    if cmd == "disconnect":
        print(disconnect())
        return 0
    if cmd == "evidence":
        last, _w = _auto_mark()
        print(crash_evidence(last) or "no crash in evidence")
        return 0
    if cmd in ("send", "share", "flush"):
        kind, note, auto, force, link = "manual", "", False, False, False
        rest = list(argv[1:])
        while rest:
            a = rest.pop(0)
            if a == "--kind" and rest:
                kind = rest.pop(0)
            elif a == "--note" and rest:
                note = rest.pop(0)
            elif a == "--auto":
                auto, force = True, True
            elif a == "--link":
                link = True
            else:
                note = (note + " " + a).strip()
        if cmd == "flush":
            sent, error = flush()
            print(f"sent: {', '.join(sent) or 'nothing'}" + (f"\n{error}" if error else ""))
            return 0 if not error else 1
        if link or (not status()["connected"] and not FAKE_REMOTE and not auto):
            ok, msg = share_link(None, kind, note)
        else:
            ok, msg = auto_send(None, False, kind, force=force) if auto else send(None, kind, note)
        print(msg)
        return 0 if ok else 1
    print("usage: reports.py status | connect | disconnect | send [--kind K] [--note TEXT] [--auto] [--link] | flush | evidence")
    return 2


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
