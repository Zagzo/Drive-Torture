#!/usr/bin/env python3
"""
Drive Torture v2 - destructive 24/7 burn-in + wipe for failing HDDs.
Web UI, automatic drive discovery, auto-resume after reboot / power loss.
!!! Torture test and wipes DESTROY ALL DATA on the selected drive !!!
  sudo python3 drive_torture.py          run (normally via systemd)
  sudo python3 drive_torture.py --list   show connected drives and whether they're selectable
"""
import errno, hmac, json, mmap, os, random, secrets, signal, subprocess, sys, threading, time, traceback
from collections import deque
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE, "config.json")
STATE_PATH = os.path.join(BASE, "state.json")
LOG_DIR = os.path.join(BASE, "logs")
os.makedirs(LOG_DIR, exist_ok=True)

DEFAULT_CFG = {"port": 8088, "password": "", "seek_minutes": 30, "run_smart_long": True,
               "auto_arm_smart_failing": False, "quick_wipe_mib": 64}
CHUNK = 4 * 1024 * 1024
CHECKPOINT_SECS = 30
PATTERNS = {"0x55": 0x55, "0xAA": 0xAA, "0xFF": 0xFF, "0x00": 0x00, "random": None}
MODE_NAMES = {"torture": "Torture test", "wipe_quick": "Quick wipe", "wipe_full": "Full wipe"}
MEMBER_FS = {"linux_raid_member": "a RAID array", "LVM2_member": "LVM", "zfs_member": "a ZFS pool",
             "bcache": "bcache", "ceph_bluestore": "Ceph"}
LSBLK_COLS = "NAME,KNAME,SIZE,MODEL,SERIAL,TRAN,TYPE,MOUNTPOINT,FSTYPE,UUID,PARTUUID,LABEL,PARTLABEL,RO"
GONE = (errno.ENODEV, errno.ENXIO, errno.ENOENT)

CFG, TASKSETS = {}, {}
LOCK = threading.RLock()
STOP = threading.Event()
EVENTS = deque(maxlen=300)
SMART = {}          # serial -> latest SMART summary
WORKERS = {}        # serial -> Thread


# ================================================================ basics
def log(msg, serial=None):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + (f"[{serial}] " if serial else "") + msg
    print(line, flush=True)
    with LOCK:
        EVENTS.appendleft(line)
    try:
        with open(os.path.join(LOG_DIR, "events.log"), "a") as f:
            f.write(line + "\n")
    except Exception:
        pass


def run(cmd, timeout=180):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except Exception as e:
        return subprocess.CompletedProcess(cmd, 255, "", str(e))


def sj(cmd, timeout=180):
    try:
        return json.loads(run(cmd, timeout).stdout or "{}")
    except Exception:
        return {}


def load_config():
    cfg = dict(DEFAULT_CFG)
    try:
        with open(CONFIG_PATH) as f:
            cfg.update(json.load(f))
    except FileNotFoundError:
        pass
    if not cfg.get("password"):
        cfg["password"] = secrets.token_urlsafe(9)
        with open(CONFIG_PATH, "w") as f:
            json.dump(cfg, f, indent=2)
        os.chmod(CONFIG_PATH, 0o600)
        print(f"Created {CONFIG_PATH} with a new web UI password.", flush=True)
    return cfg


def load_state():
    try:
        with open(STATE_PATH) as f:
            return json.load(f)
    except Exception:
        return {"total_seconds": 0, "drives": {}}


STATE = load_state()


def save_state():
    with LOCK:
        data = json.dumps(STATE, indent=1)
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, STATE_PATH)


def drive_state(serial):
    with LOCK:
        return STATE["drives"].setdefault(serial, {
            "cycle": 1, "task_index": 0, "offset": 0, "progress": 0.0, "task_started_at": None,
            "task_elapsed": 0, "drive_elapsed": 0, "status": "idle", "message": "", "dev": None,
            "model": None, "size": 0, "speed_text": "", "errors": {"read": 0, "write": 0, "verify": 0},
            "task_errors": 0, "job_errors": 0, "history": [], "gen": 0})


# ================================================================ discovery
_FSTAB = {"mtime": None, "keys": set()}


def fstab_keys():
    try:
        mt = os.stat("/etc/fstab").st_mtime
    except OSError:
        return set()
    if _FSTAB["mtime"] != mt:
        keys = set()
        with open("/etc/fstab") as f:
            for line in f:
                parts = line.split("#", 1)[0].split()
                if parts:
                    keys.add(parts[0].replace('"', ""))
        _FSTAB.update(mtime=mt, keys=keys)
    return _FSTAB["keys"]


def list_disks():
    try:
        devs = json.loads(run(["lsblk", "-J", "-b", "-o", LSBLK_COLS]).stdout)["blockdevices"]
    except Exception:
        return []
    fk = fstab_keys()
    fdev = {os.path.realpath(k) for k in fk if k.startswith("/dev/")}
    disks = []
    for d in devs:
        if d.get("type") != "disk" or d["name"].startswith(("zram", "loop", "ram", "sr")):
            continue
        nodes = []

        def walk(n):
            nodes.append(n)
            for c in n.get("children") or []:
                walk(c)
        walk(d)
        in_fstab = holders = False
        for n in nodes:
            kn = n.get("kname") or n["name"]
            if "/dev/" + kn in fdev or "/dev/" + n["name"] in fdev:
                in_fstab = True
            for key in ("uuid", "partuuid", "label", "partlabel"):
                if n.get(key) and f"{key.upper()}={n[key]}" in fk:
                    in_fstab = True
            try:
                if os.listdir(f"/sys/class/block/{kn}/holders"):
                    holders = True
            except OSError:
                pass
        disks.append({
            "name": d["name"], "dev": "/dev/" + d["name"], "size": int(d.get("size") or 0),
            "model": (d.get("model") or "").strip(), "serial": (d.get("serial") or "").strip(),
            "tran": d.get("tran") or "", "mounts": [n["mountpoint"] for n in nodes if n.get("mountpoint")],
            "parts": [n.get("kname") or n["name"] for n in nodes[1:] if n.get("type") == "part"],
            "members": sorted({MEMBER_FS[n["fstype"]] for n in nodes if n.get("fstype") in MEMBER_FS}),
            "in_fstab": in_fstab, "holders": holders,
            "ro": str(d.get("ro")).lower() in ("1", "true")})
    return disks


def busy(dev):
    """True if something (imported ZFS pool, mdadm, LVM, a mount...) holds the disk exclusively."""
    try:
        fd = os.open(dev, os.O_RDONLY | os.O_EXCL)
    except OSError as e:
        return e.errno == errno.EBUSY
    os.close(fd)
    return False


def why_not(d, disks, probe=True):
    """Reason this disk must NOT be touched, or None if it's safe.
    Old RAID/LVM/ZFS signatures are fine (they get erased) - only ACTIVE use blocks."""
    if d["name"].startswith("mmcblk"):
        return "ZimaBoard built-in eMMC (system disk)"
    if d["mounts"]:
        return "in use - mounted at " + ", ".join(d["mounts"])
    if d["in_fstab"]:
        return "listed in /etc/fstab - remove that line first (or Ubuntu may hang at boot)"
    if d["holders"]:
        return "in use by an active RAID / LVM / device-mapper device - stop it first"
    if d["ro"]:
        return "read-only"
    if not d["serial"]:
        return "no serial number reported (USB adapter?) - can't track it safely"
    if sum(x["serial"] == d["serial"] for x in disks) > 1:
        return "duplicate serial number (cheap USB adapter?) - can't tell drives apart"
    if d["size"] < (1 << 30):
        return "too small / no media"
    if probe and busy(d["dev"]):
        if "a ZFS pool" in d["members"]:
            return "ZFS pool is imported on this machine - run: sudo zpool export <poolname>"
        return "device is busy (held open by another program)"
    return None


SMART_IDS = [(5, "realloc"), (10, "spin_retry"), (187, "reported_uncorrect"), (188, "cmd_timeout"),
             (196, "realloc_events"), (197, "pending"), (198, "uncorrect"), (199, "crc")]
SNAP_KEYS = ("passed", "temp", "hours", "power_cycles", "realloc", "realloc_events", "pending", "uncorrect",
             "reported_uncorrect", "cmd_timeout", "spin_retry", "crc", "last_selftest")
CHANGE_KEYS = ("passed", "realloc", "realloc_events", "pending", "uncorrect", "reported_uncorrect",
               "cmd_timeout", "spin_retry", "crc", "last_selftest", "power_cycles")
HROWS = [("passed", "SMART overall health"), ("realloc", "Reallocated sectors (5)"),
         ("realloc_events", "Reallocation events (196)"), ("pending", "Pending sectors (197)"),
         ("uncorrect", "Offline uncorrectable (198)"), ("reported_uncorrect", "Reported uncorrect (187)"),
         ("cmd_timeout", "Command timeout (188)"), ("spin_retry", "Spin retry (10)"),
         ("crc", "UDMA CRC errors (199)"), ("temp", "Temperature C"), ("hours", "Power-on hours"),
         ("power_cycles", "Power cycles")]
HIST_PATH = os.path.join(BASE, "smart_history.json")
HLOCK = threading.RLock()
try:
    with open(HIST_PATH) as _f:
        HIST = json.load(_f)
except Exception:
    HIST = {}


def raw_first(a):
    """Plain count from a SMART attribute = first number of smartctl's raw string.
    (Seagate 188 packs three 16-bit counters into one 48-bit raw value.)"""
    import re
    raw = a.get("raw") or {}
    m = re.match(r"\s*(\d+)", str(raw.get("string", "")))
    return int(m.group(1)) if m else raw.get("value")


def fix_packed():
    """Convert packed Command_Timeout values already stored in the history."""
    changed = False
    with HLOCK:
        for h in HIST.values():
            for sn in [h.get("before"), h.get("latest")] + list(h.get("timeline") or []):
                v = (sn or {}).get("cmd_timeout")
                if isinstance(v, int) and v > 0xFFFF:
                    sn["cmd_timeout"] = (v >> 32) & 0xFFFF
                    changed = True
    if changed:
        save_hist()
        log("SMART history: packed Command_Timeout (188) values converted to plain counts")


def read_smart(dev):
    j = sj(["smartctl", "-i", "-H", "-A", "-l", "selftest", "-j", dev], 90)
    if not j or ("smart_status" not in j and "ata_smart_attributes" not in j):
        return {}
    attrs = {a["id"]: a for a in j.get("ata_smart_attributes", {}).get("table", [])}
    s = {"passed": j.get("smart_status", {}).get("passed"),
         "temp": j.get("temperature", {}).get("current"),
         "hours": j.get("power_on_time", {}).get("hours"),
         "power_cycles": j.get("power_cycle_count")}
    for i, k in SMART_IDS:
        s[k] = raw_first(attrs[i]) if i in attrs else None
    st = j.get("ata_smart_self_test_log", {}).get("standard", {}).get("table", [])
    if st:
        s["last_selftest"] = (f"{st[0].get('type', {}).get('string', '?')}: "
                              f"{st[0].get('status', {}).get('string', '?')} @ {st[0].get('lifetime_hours', '?')}h")
    s["updated"] = time.strftime("%H:%M:%S")
    s["suspect"] = s["passed"] is False or any(
        (s[k] or 0) > 0 for k in ("realloc", "pending", "uncorrect", "reported_uncorrect"))
    s["_info"] = {"model": j.get("model_name"), "firmware": j.get("firmware_version"),
                  "size": j.get("user_capacity", {}).get("bytes")}
    s["_attrs"] = attr_table(j)
    return s


def now_str():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def new_hist(serial, t):
    return {"serial": serial, "model": None, "firmware": None, "size": 0, "first_seen": t, "last_seen": t,
            "before": None, "latest": None, "timeline": [], "reports": {}, "latest_report_at": 0}


def save_hist():
    with HLOCK:
        tmp = HIST_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(HIST, f, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, HIST_PATH)


def save_report(dev, serial, kind):
    import re
    out = run(["smartctl", "-x", dev], 300).stdout
    if not out.strip():
        return None
    safe = re.sub(r"[^A-Za-z0-9.-]", "_", serial)
    fn = f"smart_{kind}_{safe}_{time.strftime('%Y%m%d-%H%M%S')}.txt"
    head = (f"Drive serial : {serial}\nCaptured     : {time.strftime('%Y-%m-%d %H:%M:%S %Z')}\n"
            f"Device       : {dev}\nReport type  : {kind.upper()}\n\n")
    with open(os.path.join(LOG_DIR, fn), "w") as f:
        f.write(head + out)
    return fn


def record_smart(serial, dev, s):
    if not s or not serial:
        return
    info = s.get("_info") or {}
    with LOCK:
        mode = (STATE["drives"].get(serial) or {}).get("mode", "idle")
    t = now_str()
    cur = {k: s.get(k) for k in SNAP_KEYS}
    cur["time"] = t
    attrs = s.get("_attrs") or []
    with HLOCK:
        h = HIST.setdefault(serial, new_hist(serial, t))
        h["model"] = info.get("model") or h.get("model")
        h["firmware"] = info.get("firmware") or h.get("firmware")
        h["size"] = info.get("size") or h.get("size") or 0
        h["last_seen"], h["last_dev"] = t, dev
        first = h.get("before") is None
        if first:
            h["before"] = dict(cur, attrs=attrs, source="first reading by this tool - " +
                               ("a job was already running" if mode != "idle" else "before any job"))
        prev = h.get("latest")
        if prev is None or any(prev.get(k) != cur.get(k) for k in CHANGE_KEYS):
            h["timeline"] = (h.get("timeline", []) + [cur])[-200:]
        h["latest"] = dict(cur, attrs=attrs)
        want_latest = not first and time.time() - h.get("latest_report_at", 0) > 3600
        if first or want_latest:
            h["latest_report_at"] = time.time()
    if first:
        fn = save_report(dev, serial, "before")
        with HLOCK:
            h.setdefault("reports", {}).update(before=fn, latest=fn)
    if want_latest:
        fn = save_report(dev, serial, "latest")
        if fn:
            with HLOCK:
                reps = h.setdefault("reports", {})
                old = reps.get("latest")
                reps["latest"] = fn
            if old and old != reps.get("before"):
                try:
                    os.remove(os.path.join(LOG_DIR, old))
                except OSError:
                    pass
    save_hist()


def smart_update(serial, dev):
    s = read_smart(dev)
    SMART[serial] = s
    try:
        record_smart(serial, dev, s)
    except Exception as e:
        log(f"could not record SMART history: {e!r}", serial)
    return s


def parse_smart_text(txt):
    import re
    ids = {5: "realloc", 9: "hours", 10: "spin_retry", 12: "power_cycles", 187: "reported_uncorrect",
           188: "cmd_timeout", 194: "temp", 196: "realloc_events", 197: "pending", 198: "uncorrect", 199: "crc"}
    s, info = {}, {}
    m = re.search(r"self-assessment test result:\s*(\w+)", txt)
    if m:
        s["passed"] = m.group(1).upper() == "PASSED"
    for key, pat in (("model", r"Device Model:\s*(.+)"), ("firmware", r"Firmware Version:\s*(.+)")):
        m = re.search(pat, txt)
        if m:
            info[key] = m.group(1).strip()
    m = re.search(r"User Capacity:\s*([\d,]+) bytes", txt)
    if m:
        info["size"] = int(m.group(1).replace(",", ""))
    for line in txt.splitlines():
        m = re.match(r"\s*(\d{1,3})\s+\S+\s+[-A-Za-z]+\s+\d+\s+\d+\s+\S+\s+\S+\s+(\d+)", line)
        if m and int(m.group(1)) in ids:
            s.setdefault(ids[int(m.group(1))], int(m.group(2)))
    return (s if len(s) > 1 else {}), info


def import_old_reports():
    """Use the earliest per-cycle SMART report already in logs/ as the 'before' reading."""
    import glob, re
    changed = False
    for f in sorted(glob.glob(os.path.join(LOG_DIR, "smart_*_cycle*_*.txt")), key=os.path.getmtime):
        name = os.path.basename(f)
        m = re.match(r"smart_(.+)_cycle\d+_(\d{8}-\d{6})\.txt$", name)
        if not m:
            continue
        serial = m.group(1)
        with HLOCK:
            if (HIST.get(serial) or {}).get("before"):
                continue
        try:
            with open(f, errors="replace") as fh:
                snap, info = parse_smart_text(fh.read())
        except OSError:
            continue
        if not snap:
            continue
        t = time.strftime("%Y-%m-%d %H:%M:%S", time.strptime(m.group(2), "%Y%m%d-%H%M%S"))
        snap["time"] = t
        with HLOCK:
            h = HIST.setdefault(serial, new_hist(serial, t))
            for k, v in info.items():
                h[k] = h.get(k) or v
            h["first_seen"] = t
            h["before"] = dict(snap, source="imported from earliest saved report " + name)
            h.setdefault("reports", {})["before"] = name
            h["timeline"] = [snap] + h.get("timeline", [])
            if not h.get("latest"):
                h["latest"] = dict(snap)
        log(f"SMART history: 'before' reading imported from {name}", serial)
        changed = True
    if changed:
        save_hist()


import re


def attr_table(j):
    rows = []
    for a in j.get("ata_smart_attributes", {}).get("table", []):
        fl, raw = a.get("flags") or {}, a.get("raw") or {}
        wf = str(a.get("when_failed") or "").strip()
        rows.append({"id": a.get("id"), "name": a.get("name"), "raw": raw.get("value"),
                     "raw_str": str(raw.get("string", "")).strip(), "value": a.get("value"),
                     "worst": a.get("worst"), "thresh": a.get("thresh"),
                     "flags": str(fl.get("string", "")).strip(), "prefail": bool(fl.get("prefailure")),
                     "failed": {"now": "FAILING_NOW", "past": "In_the_past"}.get(wf, wf or "-")})
    return rows


def parse_attr_text(txt):
    """Attribute table from a saved 'smartctl -x' report (fills in readings taken before this update)."""
    rows, on = [], False
    pat = re.compile(r"\s*(\d{1,3})\s+(\S+)\s+([-A-Za-z]{2,8})\s+(\d{1,3})\s+(\d{1,3})\s+(\d{1,3}|-+)\s+(\S+)\s+(.*\S)\s*$")
    for line in txt.splitlines():
        if "ATTRIBUTE_NAME" in line:
            on = True
            continue
        if not on:
            continue
        if not line.strip():
            if rows:
                break
            continue
        m = pat.match(line)
        if not m:
            continue
        flags, rs = m.group(3), m.group(8).strip()
        n = re.match(r"\d+", rs)
        rows.append({"id": int(m.group(1)), "name": m.group(2), "raw": int(n.group()) if n else None,
                     "raw_str": rs, "value": int(m.group(4)), "worst": int(m.group(5)),
                     "thresh": int(m.group(6)) if m.group(6).isdigit() else None,
                     "flags": flags, "prefail": flags.startswith("P"),
                     "failed": {"-": "-", "NOW": "FAILING_NOW", "Past": "In_the_past"}.get(m.group(7), m.group(7))})
    return rows


def backfill_attrs():
    changed = False
    with HLOCK:
        items = list(HIST.items())
    for serial, h in items:
        for key in ("before", "latest"):
            snap = h.get(key)
            fn = (h.get("reports") or {}).get(key)
            if not snap or snap.get("attrs") or not fn:
                continue
            try:
                with open(os.path.join(LOG_DIR, fn), errors="replace") as f:
                    attrs = parse_attr_text(f.read())
            except OSError:
                continue
            if attrs:
                with HLOCK:
                    snap["attrs"] = attrs
                    snap["attrs_note"] = "read from saved report " + fn
                log(f"SMART history: full '{key}' attribute table filled in from {fn}", serial)
                changed = True
    if changed:
        save_hist()


def smart_lite(s):
    return {k: v for k, v in (s or {}).items() if k != "_attrs"}


def _noattrs(snap):
    return {k: v for k, v in snap.items() if k != "attrs"} if snap else snap


def hist_view():
    with HLOCK:
        return json.loads(json.dumps({s: dict(h, timeline=h.get("timeline", [])[-50:],
                                              before=_noattrs(h.get("before")), latest=_noattrs(h.get("latest")))
                                      for s, h in HIST.items()}))


def hist_detail(serial):
    with HLOCK:
        h = HIST.get(serial)
        return json.loads(json.dumps(h)) if h else None


ROW_IDS = {"realloc": 5, "realloc_events": 196, "pending": 197, "uncorrect": 198, "reported_uncorrect": 187,
           "cmd_timeout": 188, "spin_retry": 10, "crc": 199, "temp": 194, "hours": 9, "power_cycles": 12}
BAD_IDS = (5, 10, 187, 188, 196, 197, 198, 199)


def _fv(v):
    return "-" if v is None or v == "" else str(v)


def _hfmt(k, v):
    if v is None:
        return "-"
    if k == "passed":
        return "PASSED" if v else "FAILED"
    return str(v)


def _rawnum(a):
    m = re.match(r"\d+", str((a or {}).get("raw_str") or ""))
    if m:
        return int(m.group())
    r = (a or {}).get("raw")
    return r if isinstance(r, int) else None


def _rawtxt(a):
    s = (a or {}).get("raw_str")
    return str(s) if s not in (None, "") else _fv((a or {}).get("raw"))


def attr_lines(attrs):
    if not attrs:
        return ["  (no full attribute table stored for this reading)"]
    out = [f"{'ID':>4}  {'Attribute':<25} {'Value (raw)':<22} {'Norm':>5} {'Thresh':>6} {'Worst':>5} {'Margin':>6}  "
           f"{'Type':<8} {'Flags':<7} Failing", "  " + "-" * 108]
    for a in attrs:
        th, v = a.get("thresh"), a.get("value")
        mg = v - th if isinstance(v, int) and isinstance(th, int) and th > 0 else None
        name = str(a.get("name") or "?")[:25]
        typ = "Pre-fail" if a.get("prefail") else "Old_age"
        out.append(f"{_fv(a.get('id')):>4}  {name:<25} {_rawtxt(a)[:22]:<22} {_fv(v):>5} {_fv(th):>6} "
                   f"{_fv(a.get('worst')):>5} {_fv(mg):>6}  {typ:<8} {(a.get('flags') or '-'):<7} {a.get('failed') or '-'}")
    return out


def compare_lines(b, l):
    B = {a.get("id"): a for a in (b or [])}
    L = {a.get("id"): a for a in (l or [])}
    if not B or not L:
        return ["  (needs a full attribute table for both readings)"]
    out = [f"{'ID':>4}  {'Attribute':<25} {'Raw before':>18} {'Raw after':>18} {'Change':>10} "
           f"{'Norm before':>11} {'Norm after':>10} {'Thresh':>6}", "  " + "-" * 108]
    for i in sorted(k for k in set(B) | set(L) if k is not None):
        x, y = B.get(i) or {}, L.get(i) or {}
        rb, ra = _rawnum(x), _rawnum(y)
        d = ra - rb if rb is not None and ra is not None else None
        dtxt = "-" if d is None else f"{d:+,d}"
        warn = "  <-- WORSE" if (d or 0) > 0 and i in BAD_IDS else ""
        nb, na = x.get("value"), y.get("value")
        if y.get("prefail") and isinstance(nb, int) and isinstance(na, int) and na < nb:
            warn += "  <-- score dropped"
        name = str(y.get("name") or x.get("name") or "?")[:25]
        th = y.get("thresh", x.get("thresh"))
        out.append(f"{i:>4}  {name:<25} {_rawtxt(x)[:18]:>18} {_rawtxt(y)[:18]:>18} {dtxt:>10} "
                   f"{_fv(nb):>11} {_fv(na):>10} {_fv(th):>6}{warn}")
    return out


def timeline_lines(tl):
    if not tl:
        return ["  (no readings recorded)"]
    out = [f"  {'Date / time':<20}{'Health':<8}{'Realloc 5':>10}{'Pend 197':>10}{'Unc 198':>9}{'Rep 187':>9}"
           f"{'CRC 199':>9}  Last self-test", "  " + "-" * 108]
    for t in tl:
        out.append(f"  {str(t.get('time') or '-'):<20}{_hfmt('passed', t.get('passed')):<8}{_fv(t.get('realloc')):>10}"
                   f"{_fv(t.get('pending')):>10}{_fv(t.get('uncorrect')):>9}{_fv(t.get('reported_uncorrect')):>9}"
                   f"{_fv(t.get('crc')):>9}  {t.get('last_selftest') or '-'}")
    return out


def hist_text():
    out = ["DRIVE TORTURE - SMART BEFORE / AFTER REPORT",
           f"Generated: {time.strftime('%Y-%m-%d %H:%M:%S %Z')} on {os.uname().nodename}",
           "",
           "Value = raw value reported by the drive. Normalized = manufacturer health score (higher is better).",
           "Threshold = score at which the attribute counts as FAILED (0 = it can never trigger FAILED).",
           "Worst = lowest score ever recorded. Margin = Normalized - Threshold (only where Threshold > 0).",
           "Flags: P pre-failure, O updated online, S performance, R error rate, C event count, K auto-keep.",
           "Note (Seagate): raw values of attributes 1, 7 and 195 are packed counters, not error counts; 188 holds three counters (summary shows the first).",
           ""]
    with HLOCK:
        items = json.loads(json.dumps(HIST))
    for s, h in sorted(items.items()):
        b, l = h.get("before") or {}, h.get("latest") or {}
        reps = h.get("reports") or {}
        out += ["=" * 112,
                f"Serial number : {s}",
                f"Model         : {h.get('model') or '?'}    Firmware: {h.get('firmware') or '?'}",
                f"Capacity      : {(h.get('size') or 0) / 1e12:.2f} TB",
                f"First seen    : {h.get('first_seen')}    Last seen: {h.get('last_seen')}",
                f"BEFORE taken  : {b.get('time', '-')}  ({b.get('source', '')})",
                f"AFTER taken   : {l.get('time', '-')}",
                f"Full reports  : before = {reps.get('before') or '-'}   latest = {reps.get('latest') or '-'}   (in {LOG_DIR})",
                "",
                "SUMMARY",
                f"{'ID':>4}  {'Attribute':<30}{'Before':>14}{'After':>14}{'Change':>12}",
                "  " + "-" * 72]
        for k, label in HROWS:
            name = re.sub(r"\s*\(\d+\)$", "", label)
            rid = str(ROW_IDS.get(k, "-"))
            bv, lv = b.get(k), l.get(k)
            ch = ""
            if type(bv) is int and type(lv) is int:
                ch = f"{lv - bv:+d}"
            elif k == "passed" and bv is not None and lv is not None and bv != lv:
                ch = "CHANGED"
            out.append(f"{rid:>4}  {name:<30}{_hfmt(k, bv):>14}{_hfmt(k, lv):>14}{ch:>12}")
        out += [f"Last self-test BEFORE : {b.get('last_selftest') or '-'}",
                f"Last self-test AFTER  : {l.get('last_selftest') or '-'}",
                "", f"ALL ATTRIBUTES - BEFORE ({b.get('time', '-')})"]
        out += attr_lines(b.get("attrs"))
        out += ["", f"ALL ATTRIBUTES - AFTER ({l.get('time', '-')})"]
        out += attr_lines(l.get("attrs"))
        out += ["", "BEFORE vs AFTER - ALL ATTRIBUTES"]
        out += compare_lines(b.get("attrs"), l.get("attrs"))
        out += ["", "CHANGES OVER TIME"]
        out += timeline_lines(h.get("timeline") or [])
        out += [""]
    return "\n".join(out) + "\n"


def open_dev(dev):
    # O_EXCL on a block device = exclusive claim; nothing can mount it while we hold it
    return os.open(dev, os.O_RDWR | os.O_DIRECT | os.O_EXCL)


# ================================================================ jobs
class Job:
    """One worker's claim on a drive. If the user changes the action, 'gen' changes and this job stops."""

    def __init__(self, serial, ds):
        self.serial, self.ds, self.gen = serial, ds, ds.get("gen", 0)

    def halted(self):
        return STOP.is_set() or self.ds.get("gen", 0) != self.gen

    def set(self, **kw):
        with LOCK:
            if self.ds.get("gen", 0) == self.gen:
                self.ds.update(kw)

    def nap(self, secs):
        end = time.monotonic() + secs
        while not self.halted() and time.monotonic() < end:
            time.sleep(1)

    def err(self, kind, msg):
        with LOCK:
            if self.ds.get("gen", 0) != self.gen:
                return
            self.ds["errors"][kind] = self.ds["errors"].get(kind, 0) + 1
            self.ds["task_errors"] = self.ds.get("task_errors", 0) + 1
            self.ds["job_errors"] = self.ds.get("job_errors", 0) + 1
            n = self.ds["task_errors"]
        if n <= 500 or n % 1000 == 0:
            log(msg, self.serial)


def t_snapshot(job, d, _):
    out = run(["smartctl", "-x", d["dev"]], 300).stdout
    fn = os.path.join(LOG_DIR, f"smart_{job.serial}_cycle{job.ds['cycle']}_{time.strftime('%Y%m%d-%H%M%S')}.txt")
    with open(fn, "w") as f:
        f.write(out)
    smart_update(job.serial, d["dev"])
    log(f"SMART report saved: {fn}", job.serial)
    return True


def t_rw(job, d, pname, write):
    size, val = d["size"], PATTERNS[pname]
    buf = mmap.mmap(-1, CHUNK)
    if val is None:   # seeded, so verify still works after a reboot
        rnd = random.Random(f"{job.serial}-{job.ds['cycle']}")
        buf.write(rnd.getrandbits(CHUNK * 8).to_bytes(CHUNK, "little"))
    elif val:
        buf.write(bytes([val]) * CHUNK)
    expected = None if write else bytes(buf)
    rbuf = None if write else mmap.mmap(-1, CHUNK)
    fd = open_dev(d["dev"])
    try:
        off = job.ds["offset"]
        last_ck = last_sp = time.monotonic()
        sp_bytes = 0
        while off < size:
            if job.halted():
                return False
            n = min(CHUNK, size - off)
            try:
                if write:
                    w = os.pwrite(fd, memoryview(buf)[:n], off)
                    if w != n:
                        raise OSError(errno.EIO, f"short write {w}/{n}")
                else:
                    r = os.preadv(fd, [memoryview(rbuf)[:n]], off)
                    if r != n:
                        raise OSError(errno.EIO, f"short read {r}/{n}")
                    if rbuf[:n] != expected[:n]:
                        job.err("verify", f"VERIFY MISMATCH at offset {off} ({n} bytes, pattern {pname})")
            except OSError as e:
                if e.errno in GONE or not os.path.exists(d["dev"]):
                    log(f"drive disappeared during I/O ({e})", job.serial)
                    return False
                job.err("write" if write else "read", f"{'WRITE' if write else 'READ'} ERROR at offset {off}: {e}")
            off += n
            sp_bytes += n
            now = time.monotonic()
            if now - last_sp >= 2:
                job.set(progress=off / size * 100, speed_text=f"{sp_bytes / (now - last_sp) / 1e6:.1f} MB/s")
                sp_bytes, last_sp = 0, now
            if now - last_ck >= CHECKPOINT_SECS:
                if write:
                    try:
                        os.fsync(fd)
                    except OSError:
                        pass
                job.set(offset=off)
                last_ck = now
        if write:
            try:
                os.fsync(fd)
            except OSError:
                pass
        return True
    finally:
        os.close(fd)


def t_write(job, d, p):
    return t_rw(job, d, p, True)


def t_verify(job, d, p):
    return t_rw(job, d, p, False)


def t_seek(job, d, _):
    dur = int(CFG.get("seek_minutes", 30)) * 60
    done_before = job.ds["offset"]          # for this task, offset = seconds already done
    blocks = d["size"] // 4096 - 16
    rnd = random.Random()
    wbuf = mmap.mmap(-1, 65536)
    wbuf.write(os.urandom(65536))
    rbuf = mmap.mmap(-1, 65536)
    fd = open_dev(d["dev"])
    try:
        start = last_sp = last_ck = time.monotonic()
        ops = 0
        while True:
            now = time.monotonic()
            el = done_before + (now - start)
            if el >= dur:
                return True
            if job.halted():
                return False
            sz = rnd.choice((4096, 65536))
            off = rnd.randrange(blocks) * 4096
            wr = rnd.random() < 0.5
            try:
                if wr:
                    os.pwrite(fd, memoryview(wbuf)[:sz], off)
                else:
                    os.preadv(fd, [memoryview(rbuf)[:sz]], off)
            except OSError as e:
                if e.errno in GONE or not os.path.exists(d["dev"]):
                    log(f"drive disappeared during I/O ({e})", job.serial)
                    return False
                job.err("write" if wr else "read", f"SEEK {'WRITE' if wr else 'READ'} ERROR at {off}: {e}")
            ops += 1
            if now - last_sp >= 2:
                job.set(progress=el / dur * 100, speed_text=f"{ops / (now - last_sp):.0f} IOPS")
                ops, last_sp = 0, now
            if now - last_ck >= CHECKPOINT_SECS:
                job.set(offset=int(el))
                last_ck = now
    finally:
        os.close(fd)


def t_smart_long(job, d, _):
    dev = d["dev"]
    job.set(speed_text="drive is testing itself")
    st = sj(["smartctl", "-c", "-j", dev]).get("ata_smart_data", {}).get("self_test", {})
    if (st.get("status", {}).get("value", 0) & 0xF0) != 0xF0:
        r = run(["smartctl", "-t", "long", dev])
        if r.returncode & 0x06:
            log("could not start SMART extended test (unsupported / USB bridge?) - skipping", job.serial)
            return True
        log("SMART extended self-test started", job.serial)
    expected = st.get("polling_minutes", {}).get("extended", 600)
    deadline = time.time() + max(expected * 3, 120) * 60
    while True:
        job.nap(60)
        if job.halted():
            if not STOP.is_set():
                run(["smartctl", "-X", dev])
                log("SMART self-test aborted (job stopped)", job.serial)
            return False
        if not os.path.exists(dev):
            return False
        s = sj(["smartctl", "-c", "-j", dev]).get("ata_smart_data", {}).get("self_test", {}).get("status", {})
        if (s.get("value", 0) & 0xF0) == 0xF0:
            job.set(progress=100 - s.get("remaining_percent", 100))
        else:
            log(f"SMART extended self-test finished: {s.get('string', 'unknown result')}", job.serial)
            smart_update(job.serial, dev)
            return True
        if time.time() > deadline:
            run(["smartctl", "-X", dev])
            log("SMART extended self-test took far too long - aborted (that alone is a bad sign)", job.serial)
            return True


def t_quickwipe(job, d, _):
    size = d["size"]
    n = max(CHUNK, int(CFG.get("quick_wipe_mib", 64)) * 1024 * 1024 // CHUNK * CHUNK)
    n = min(n, size // 2 // CHUNK * CHUNK)
    zero = mmap.mmap(-1, CHUNK)                 # anonymous mmap is zero-filled
    total, done = 2 * n, 0
    fd = open_dev(d["dev"])
    try:
        for a, b in ((0, n), (size - n, size)):
            off = a
            while off < b:
                if job.halted():
                    return False
                k = min(CHUNK, b - off)
                try:
                    os.pwrite(fd, memoryview(zero)[:k], off)
                except OSError as e:
                    if e.errno in GONE:
                        return False
                    job.err("write", f"WRITE ERROR at offset {off}: {e}")
                off += k
                done += k
                job.set(progress=done / total * 100)
        try:
            os.fsync(fd)
        except OSError:
            pass
    finally:
        os.close(fd)
    return True


def refresh_dev(dev):
    run(["blockdev", "--rereadpt", dev], 60)
    run(["udevadm", "trigger", "--action=change", dev], 60)
    run(["udevadm", "settle", "--timeout=30"], 60)


def zero_ends(job, dev, size, n):
    """Zero the first and last n bytes of a disk or partition (ZFS keeps 2 labels at each end)."""
    n = min(n, size // 2) // 4096 * 4096
    if n <= 0:
        return
    zero = mmap.mmap(-1, n)
    fd = os.open(dev, os.O_RDWR | os.O_DIRECT | os.O_EXCL)
    try:
        for off in (0, (size - n) // 4096 * 4096):
            try:
                os.pwrite(fd, zero, off)
            except OSError as e:
                if e.errno in GONE:
                    raise
                job.err("write", f"WRITE ERROR clearing {dev} at offset {off}: {e}")
        os.fsync(fd)
    finally:
        os.close(fd)


def t_sigclear(job, d, _):
    dev, n = d["dev"], 4 * 1024 * 1024
    for p in d.get("parts", []):
        if job.halted():
            return False
        try:
            with open(f"/sys/class/block/{p}/size") as f:
                psize = int(f.read()) * 512
        except OSError:
            continue
        run(["zpool", "labelclear", "-f", "/dev/" + p], 120)     # only if ZFS tools are installed
        zero_ends(job, "/dev/" + p, psize, n)
        run(["wipefs", "-a", "-f", "/dev/" + p], 300)
    run(["wipefs", "-a", "-f", dev], 300)
    zero_ends(job, dev, d["size"], n)
    refresh_dev(dev)
    job.set(progress=100.0)
    log("old partition table / filesystem / ZFS / RAID / LVM signatures erased", job.serial)
    return True


TASK_FUNCS = {"snapshot": t_snapshot, "write": t_write, "verify": t_verify, "seek": t_seek,
              "smart_long": t_smart_long, "quickwipe": t_quickwipe, "sigclear": t_sigclear}


def build_tasksets():
    t = [("sigclear", None, "Erase old partition table + ZFS/RAID/LVM signatures"), ("snapshot", None, "SMART snapshot (saved to logs/)")]
    for p in PATTERNS:
        t.append(("write", p, f"Write pattern {p} to entire disk"))
        t.append(("verify", p, f"Read back + verify pattern {p}"))
    t.append(("seek", None, f"Random seek storm, read+write ({CFG.get('seek_minutes', 30)} min)"))
    if CFG.get("run_smart_long", True):
        t.append(("smart_long", None, "SMART extended self-test"))
    mib = CFG.get("quick_wipe_mib", 64)
    return {
        "torture": t,
        "wipe_quick": [("sigclear", None, "Erase old partition table + ZFS/RAID/LVM signatures"), ("quickwipe", None, f"Quick wipe: zero first + last {mib} MiB (partitions/filesystems)")],
        "wipe_full": [("sigclear", None, "Erase old partition table + ZFS/RAID/LVM signatures"), ("write", "0x00", "Full wipe: write zeros to every sector"),
                      ("verify", "0x00", "Full wipe: verify every sector reads back as zero"),
                      ("snapshot", None, "SMART snapshot after wipe")]}


def start_action(serial, action, then=None):
    with LOCK:
        ds = drive_state(serial)
        ds["gen"] = ds.get("gen", 0) + 1         # stops any job currently running on this drive
        if action == "stop":
            ds.update(mode="idle", status="stopped", message="stopped by user", speed_text="", queue=[])
        else:
            ds.update(mode=action, task_index=0, offset=0, progress=0.0, task_started_at=None,
                      task_elapsed=0, task_errors=0, job_errors=0, status="queued",
                      message="starting...", speed_text="", queue=list(then or []))
    save_state()


def valid_queue(steps):
    """A Torture test never finishes, so it may only be the LAST step of a queue."""
    if not steps or len(steps) > 6:
        return False
    if any(not isinstance(s, str) or s not in MODE_NAMES for s in steps):
        return False
    return "torture" not in steps[:-1]


def worker(serial):
    with LOCK:
        ds = STATE["drives"][serial]
        job = Job(serial, ds)
    while not job.halted():
        mode = ds.get("mode", "idle")
        if mode not in TASKSETS:
            break
        tasks = TASKSETS[mode]
        disks = list_disks()
        d = next((x for x in disks if x["serial"] == serial), None)
        if not d:
            if ds.get("status") != "missing":
                log("drive not connected - waiting for it to appear", serial)
            job.set(status="missing", message="not connected - waiting for it", speed_text="")
            job.nap(15)
            continue
        why = why_not(d, disks)
        if why:
            if ds.get("status") != "blocked":
                log("REFUSING to touch drive: " + why, serial)
            job.set(status="blocked", message=why, speed_text="")
            job.nap(30)
            continue
        if ds["task_index"] >= len(tasks):
            job.set(task_index=0)
        kind, arg, label = tasks[ds["task_index"]]
        job.set(status="running", dev=d["dev"], model=d["model"], size=d["size"], message="")
        if not ds.get("task_started_at"):
            job.set(task_started_at=time.time(), task_elapsed=0, offset=0, progress=0.0, task_errors=0)
            log(f"{MODE_NAMES[mode]}: START '{label}' on {d['dev']}", serial)
        else:
            log(f"{MODE_NAMES[mode]}: RESUME '{label}' at {ds['progress']:.2f}% on {d['dev']}", serial)
        try:
            done = TASK_FUNCS[kind](job, d, arg)
        except Exception as e:
            traceback.print_exc()
            if job.halted():
                break
            log(f"task error: {e!r} - retrying in 30s", serial)
            job.set(status="error", message=f"{e} - retrying in 30s")
            job.nap(30)
            continue
        if not done:
            continue
        finished = False
        with LOCK:
            if ds.get("gen", 0) != job.gen:
                break
            entry = {"cycle": ds["cycle"], "task": label, "seconds": int(ds["task_elapsed"]),
                     "errors": ds.get("task_errors", 0), "finished": time.strftime("%Y-%m-%d %H:%M:%S")}
            ds["history"] = (ds.get("history", []) + [entry])[-100:]
            ds.update(task_index=ds["task_index"] + 1, offset=0, progress=0.0, task_started_at=None)
            if ds["task_index"] >= len(tasks):
                ds["task_index"] = 0
                if mode == "torture":
                    ds["cycle"] += 1
                else:
                    finished = True
                    nerr = ds.get("job_errors", 0)
                    ds["last_done"] = {"mode": mode, "finished": entry["finished"], "errors": nerr}
                    q = list(ds.get("queue") or [])
                    if q:
                        nxt = q.pop(0)
                        ds.update(mode=nxt, queue=q, task_index=0, offset=0, progress=0.0,
                                  task_started_at=None, task_elapsed=0, task_errors=0, job_errors=0,
                                  status="queued", speed_text="",
                                  message=f"{MODE_NAMES[mode]} finished with {nerr} errors - "
                                          f"{MODE_NAMES[nxt]} is next")
                    else:
                        ds.update(mode="idle", status="done", progress=100.0, speed_text="",
                                  message=f"{MODE_NAMES[mode]} completed {entry['finished']} "
                                          f"with {nerr} errors")
        save_state()
        log(f"DONE '{label}' in {entry['seconds']}s, {entry['errors']} errors", serial)
        if finished:
            run(["blockdev", "--rereadpt", d["dev"]])
            log(f"{MODE_NAMES[mode]} COMPLETED", serial)
            with LOCK:
                nxt = ds.get("mode", "idle")
            if nxt not in MODE_NAMES:
                break
            log(f"QUEUE: {MODE_NAMES[nxt]} starting automatically", serial)


# ================================================================ background threads
def manager():
    while not STOP.is_set():
        with LOCK:
            active = [s for s, ds in STATE["drives"].items() if ds.get("mode", "idle") != "idle"]
        for s in active:
            w = WORKERS.get(s)
            if not (w and w.is_alive()):
                w = threading.Thread(target=worker, args=(s,), daemon=True)
                WORKERS[s] = w
                w.start()
        STOP.wait(2)


def ticker():
    last = last_save = time.monotonic()
    while not STOP.is_set():
        STOP.wait(1)
        now = time.monotonic()
        dt, last = now - last, now
        with LOCK:
            any_running = False
            for ds in STATE["drives"].values():
                if ds.get("status") == "running":
                    ds["task_elapsed"] = ds.get("task_elapsed", 0) + dt
                    ds["drive_elapsed"] = ds.get("drive_elapsed", 0) + dt
                    any_running = True
            if any_running:
                STATE["total_seconds"] = STATE.get("total_seconds", 0) + dt
        if now - last_save >= 15:
            save_state()
            last_save = now


def smart_poller():
    last_full = 0
    while not STOP.is_set():
        disks = list_disks()
        full = time.time() - last_full > 300
        for d in disks:
            if d["serial"] and (full or d["serial"] not in SMART):
                smart_update(d["serial"], d["dev"])
        if full:
            last_full = time.time()
        if CFG.get("auto_arm_smart_failing"):
            for d in disks:
                with LOCK:
                    known = d["serial"] in STATE["drives"]
                if (SMART.get(d["serial"]) or {}).get("suspect") and not known and not why_not(d, disks):
                    log("AUTO-START: SMART problems detected -> starting torture test", d["serial"])
                    start_action(d["serial"], "torture")
        STOP.wait(10)


# ================================================================ web UI
HTML = r"""<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>Drive Torture</title><style>
body{font-family:system-ui,sans-serif;background:#111;color:#ddd;margin:0;padding:16px}
h1{margin:0 0 4px}.muted{color:#888}.big{font-size:1.35em;font-weight:600}
.card{background:#1c1c1c;border:1px solid #333;border-radius:8px;padding:14px;margin:12px 0}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(420px,1fr));gap:12px}
.bar{height:18px;background:#333;border-radius:9px;overflow:hidden;margin:6px 0}.bar>div{height:100%;background:#e0482c}
table{width:100%;border-collapse:collapse}td,th{padding:4px 6px;border-bottom:1px solid #2a2a2a;text-align:left;vertical-align:top}
.bad{color:#ff6b5b}.ok{color:#6bd36b}.warn{color:#f0c040}
button{background:#333;color:#eee;border:1px solid #555;border-radius:5px;padding:5px 10px;margin:2px;cursor:pointer}
button.danger{background:#7a1d12;border-color:#b33}
.tag{font-size:.8em;padding:1px 6px;border-radius:4px;background:#5a4500;color:#ffd75e}
a{color:#7ab7ff}
.modal{position:fixed;inset:0;background:rgba(0,0,0,.75);display:none;align-items:flex-start;justify-content:center;z-index:50;overflow:auto;padding:30px 10px}
.modal.open{display:flex}
.mbox{background:#1c1c1c;border:1px solid #444;border-radius:8px;padding:16px;width:min(1250px,100%)}
.tabs button.on{background:#e0482c;border-color:#e0482c}
td.num,th.num{text-align:right}
tr.fail td{background:#4a1410}
tr.near td{background:#3d2a00}
code{font-family:ui-monospace,monospace}
pre{white-space:pre-wrap;font-size:12px;max-height:350px;overflow:auto}
</style></head><body>
<h1>Drive Torture</h1>
<div>Time taken so far: <span id=total class=big>-</span> <span id=auto class=warn></span></div>
<div id=drives class=grid></div>
<div class=card><h3>Drives connected to this ZimaBoard right now</h3>
<div style="overflow-x:auto"><table id=conn></table></div>
<p class=muted>Drives are detected automatically. Drives the system is using (boot disk, mounted, in /etc/fstab, RAID/LVM/ZFS) are locked 🔒 and can't be selected.</p></div>
<div class=card><h3>SMART history — before vs current / after <span class=muted>(every drive ever seen, connected or not)</span></h3>
<div><a href="/smart-report.txt" target=_blank>📄 Text report for all drives (for RMA)</a></div>
<div id=hist></div></div>
<div id=smodal class=modal><div class=mbox id=mbox></div></div>
<div class=card><h3>Event log</h3><pre id=ev></pre></div>
<script>
const MODES={torture:'Torture test',wipe_quick:'Quick wipe',wipe_full:'Full wipe',idle:'Idle'};
const DESC={torture:'TORTURE TEST - erases everything and runs until you stop it',
 wipe_quick:'QUICK WIPE - destroys partition tables and filesystems',
 wipe_full:'FULL WIPE - writes zeros over every sector, then verifies'};
function dur(s){s=Math.floor(s||0);const d=Math.floor(s/86400),h=Math.floor(s%86400/3600),m=Math.floor(s%3600/60);return (d?d+'d ':'')+h+'h '+m+'m '+(s%60)+'s'}
function gb(b){return b>=1e12?(b/1e12).toFixed(1)+' TB':(b/1e9).toFixed(0)+' GB'}
function esc(s){return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function btn(s,a,label,danger,extra){return `<button data-s="${esc(s)}" data-a="${a}"${extra?` data-x="${extra}"`:''}${danger?' class=danger':''}>${label}</button>`}
function startBtns(s){return btn(s,'torture','Torture test',1)+btn(s,'wipe_quick','Quick wipe',1)+btn(s,'wipe_full','Full wipe',1)+btn(s,'wipe_full','Full wipe → Torture test',1,'torture')}
function queueBtns(s,d){const q=d.queue||[];
 if(d.mode==='torture'||q.includes('torture')) return q.length?btn(s,'clear_queue','Clear queue'):'';
 return btn(s,'enqueue','+ Queue Torture test',1,'torture')+btn(s,'enqueue','+ Queue Full wipe',1,'wipe_full')+(q.length?btn(s,'clear_queue','Clear queue'):'')}
function smartCell(sm){
 if(!sm||!Object.keys(sm).length) return '<span class=muted>?</span>';
 let h=sm.passed===false?'<b class=bad>FAILED</b>':sm.passed?'<span class=ok>PASSED</span>':'?';
 if(sm.suspect) h+=` <span class=tag>⚠ realloc ${sm.realloc??0} · pending ${sm.pending??0} · uncorr ${sm.uncorrect??0}</span>`;
 return h}
async function act(serial,action,extra){
 const plan=action==='enqueue'?[extra]:[action].concat(extra?[extra]:[]);
 let confirm='';
 if(['stop','forget','clear_queue'].includes(action)){
  if(!window.confirm(`${action.replace('_',' ').toUpperCase()} - drive ${serial}?`)) return;
 } else {
  confirm=prompt(`${action==='enqueue'?'ADD TO QUEUE:\n':''}${plan.map(m=>DESC[m]).join('\nTHEN ')}\n\nDrive serial: ${serial}\nALL DATA ON THIS DRIVE WILL BE DESTROYED.\n\nType the LAST 4 characters of the serial to confirm:`);
  if(confirm===null) return;
 }
 let pw=localStorage.getItem('dt_pw')||prompt('Web UI password (see /opt/drive-torture/config.json):');
 if(pw===null) return;
 const body={serial,action,confirm,password:pw};
 if(action==='enqueue') body.mode=extra; else if(extra) body.then=[extra];
 const r=await fetch('/api/action',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
 const j=await r.json().catch(()=>({ok:false,error:'bad response'}));
 if(r.status===403) localStorage.removeItem('dt_pw'); else localStorage.setItem('dt_pw',pw);
 alert(j.ok?'OK: '+j.message:'Error: '+j.error); tick();
}
document.addEventListener('click',e=>{const b=e.target.closest('button[data-a]');if(b)act(b.dataset.s,b.dataset.a,b.dataset.x)});
const HROWS=[['passed','SMART overall health','-'],['realloc','Reallocated sectors',5],['realloc_events','Reallocation events',196],['pending','Pending sectors',197],['uncorrect','Offline uncorrectable',198],['reported_uncorrect','Reported uncorrect',187],['cmd_timeout','Command timeout',188],['spin_retry','Spin retry',10],['crc','UDMA CRC errors',199],['last_selftest','Last self-test','-'],['temp','Temperature °C',194],['hours','Power-on hours',9],['power_cycles','Power cycles',12]];
const HBAD=['realloc','realloc_events','pending','uncorrect','reported_uncorrect','cmd_timeout','spin_retry','crc'];
function hv(k,v){if(v===undefined||v===null)return '<span class=muted>-</span>';if(k==='passed')return v?'<span class=ok>PASSED</span>':'<b class=bad>FAILED</b>';return esc(typeof v==='number'?v.toLocaleString():v)}
function hdiff(k,a,b){if(a==null||b==null)return '';
 if(k==='passed')return a===b?'':(b?'<span class=ok>recovered</span>':'<b class=bad>PASSED → FAILED</b>');
 if(typeof a!=='number'||typeof b!=='number')return a===b?'':'<span class=warn>changed</span>';
 const d=b-a;if(!d)return '<span class=muted>±0</span>';
 return `<span class="${HBAD.includes(k)?(d>0?'bad':'ok'):''}">${d>0?'+':''}${d.toLocaleString()}</span>`}
let lastHist='';
function renderHist(j){
 const conn={};for(const x of j.connected)if(x.serial)conn[x.serial]=x.dev;CONN=conn;
 const key=JSON.stringify([j.history,conn]);if(key===lastHist)return;lastHist=key;
 let h='';
 for(const [s,x] of Object.entries(j.history||{}).sort((a,b)=>(b[1].last_seen||'').localeCompare(a[1].last_seen||''))){
  const b=x.before||{},l=x.latest||{},c=conn[s],r=x.reports||{},tl=x.timeline||[];
  h+=`<div class=card style="background:#161616">
  <div class=big>${esc(x.model||'?')} <span class=muted>· Serial</span> ${esc(s)}</div>
  <div class=muted>${gb(x.size||0)} · firmware ${esc(x.firmware||'?')} · ${c?`<span class=ok>connected (${esc(c)})</span>`:'<span class=warn>not connected</span>'} · first seen ${esc(x.first_seen)} · last seen ${esc(x.last_seen)}</div>
  <table style="margin-top:8px"><tr><th>ID</th><th>Attribute</th><th>Before<br><span class=muted>${esc(b.time||'-')}</span></th><th>${c?'Current':'After (last reading)'}<br><span class=muted>${esc(l.time||'-')}</span></th><th>Change</th></tr>
  ${HROWS.map(([k,n,id])=>`<tr><td class=muted>${id}</td><td>${n}</td><td>${hv(k,b[k])}</td><td>${hv(k,l[k])}</td><td>${hdiff(k,b[k],l[k])}</td></tr>`).join('')}</table>
  <div class=muted style="margin-top:6px">Before: ${esc(b.source||'-')}</div>
  <div style="margin-top:6px"><button data-smart="${esc(s)}">🔍 Full S.M.A.R.T. table</button> Full smartctl reports: ${r.before?`<a href="/reports/${encodeURIComponent(r.before)}" target=_blank>Before</a>`:'-'} · ${r.latest?`<a href="/reports/${encodeURIComponent(r.latest)}" target=_blank>Latest</a>`:'-'}</div>
  <details style="margin-top:6px"><summary>Changes over time (${tl.length})</summary><table><tr><th>Date / time</th><th>Health</th><th>Realloc (5)</th><th>Pending (197)</th><th>Uncorr (198)</th><th>Rep. uncorr (187)</th><th>CRC (199)</th><th>Self-test</th></tr>
  ${tl.slice().reverse().map(t=>`<tr><td>${esc(t.time)}</td><td>${hv('passed',t.passed)}</td><td>${hv('',t.realloc)}</td><td>${hv('',t.pending)}</td><td>${hv('',t.uncorrect)}</td><td>${hv('',t.reported_uncorrect)}</td><td>${hv('',t.crc)}</td><td>${esc(t.last_selftest||'-')}</td></tr>`).join('')}</table></details></div>`;
 }
 document.getElementById('hist').innerHTML=h||'<div class=muted>No SMART readings recorded yet.</div>';
}
let CONN={},SM={serial:null,tab:'current',data:null};
const HBADID=[5,10,187,188,196,197,198,199];
function nv(v){return v===undefined||v===null||v===''?'<span class=muted>-</span>':esc(typeof v==='number'?v.toLocaleString():v)}
function rawNum(a){if(!a)return null;const m=String(a.raw_str??'').match(/^\d+/);return m?Number(m[0]):(typeof a.raw==='number'?a.raw:null)}
function rawTxt(a){return a&&a.raw_str!=null&&a.raw_str!==''?esc(a.raw_str):nv(a&&a.raw)}
function freshScore(a){return a.value>200?253:a.value>100?200:100}
function attrTable(attrs){
 if(!attrs||!attrs.length)return '<div class=muted>No full attribute table stored for this reading.</div>';
 return '<div style="overflow-x:auto"><table><tr><th class=num>ID</th><th>Attribute</th><th>Value</th><th class=num>Normalized</th><th class=num>Threshold</th><th class=num>Worst</th><th class=num>Margin</th><th>Type</th><th>Flags</th><th>Failing</th></tr>'+
 attrs.map(a=>{const m=(a.thresh>0&&typeof a.value==='number')?a.value-a.thresh:null;
  const failing=a.failed&&a.failed!=='-',near=m!==null&&m<=10&&a.value<freshScore(a),cls=failing?'fail':(near?'near':'');
  const bad=HBADID.includes(a.id)&&rawNum(a)>0;
  return `<tr class="${cls}"><td class=num>${a.id}</td><td>${esc(a.name)}</td><td class="${bad?'bad':''}">${rawTxt(a)}</td><td class=num>${nv(a.value)}</td><td class=num>${nv(a.thresh)}</td><td class=num>${nv(a.worst)}</td><td class="num ${near?'bad':''}">${m===null?'<span class=muted>-</span>':m}</td><td>${a.prefail?'<b>Pre-fail</b>':'Old age'}</td><td><code>${esc(a.flags||'-')}</code></td><td class="${failing?'bad':''}">${esc(a.failed||'-')}</td></tr>`}).join('')+'</table></div>'}
function cmpTable(b,l){
 const B={},L={};(b||[]).forEach(a=>B[a.id]=a);(l||[]).forEach(a=>L[a.id]=a);
 const ids=[...new Set([...Object.keys(B),...Object.keys(L)])].map(Number).sort((x,y)=>x-y);
 if(!ids.length||!(b||[]).length||!(l||[]).length)return '<div class=muted>Needs a full attribute table for both readings.</div>';
 return '<div style="overflow-x:auto"><table><tr><th class=num>ID</th><th>Attribute</th><th>Value before</th><th>Value now</th><th class=num>Change</th><th class=num>Norm. before</th><th class=num>Norm. now</th><th class=num>Threshold</th><th class=num>Worst now</th></tr>'+
 ids.map(i=>{const x=B[i]||{},y=L[i]||{},rb=rawNum(x),ra=rawNum(y),d=(rb!==null&&ra!==null)?ra-rb:null;
  const dc=!d?'muted':(HBADID.includes(i)?(d>0?'bad':'ok'):'');
  const nd=(y.prefail&&typeof x.value==='number'&&typeof y.value==='number'&&y.value<x.value)?'bad':'';
  return `<tr><td class=num>${i}</td><td>${esc(y.name||x.name)}</td><td>${rawTxt(x)}</td><td>${rawTxt(y)}</td><td class="num ${dc}">${d===null?'-':(d>0?'+':'')+d.toLocaleString()}</td><td class=num>${nv(x.value)}</td><td class="num ${nd}">${nv(y.value)}</td><td class=num>${nv(y.thresh??x.thresh)}</td><td class=num>${nv(y.worst)}</td></tr>`}).join('')+'</table></div>'}
function snapHead(s,label){return `<div style="margin-bottom:8px"><b>${label}</b> — taken <b>${esc(s.time||'-')}</b> · Health ${hv('passed',s.passed)} · Temp ${nv(s.temp)}°C · Power-on ${nv(s.hours)} h · Power cycles ${nv(s.power_cycles)} · Last self-test: ${esc(s.last_selftest||'-')}${s.source?`<br><span class=muted>${esc(s.source)}</span>`:''}${s.attrs_note?` <span class=muted>· table ${esc(s.attrs_note)}</span>`:''}</div>`}
const SLEGEND=`<div class=muted style="margin-top:12px;font-size:.9em;line-height:1.6">
<b>Value</b> = raw value reported by the drive · <b>Normalized</b> = manufacturer's health score (higher is better) · <b>Threshold</b> = score at which the attribute counts as FAILED (0 = it can never trigger FAILED) · <b>Worst</b> = lowest score ever · <b>Margin</b> = Normalized − Threshold (orange row = 10 or less <i>and</i> dropped from its starting score, i.e. really close to failing) · <b>Failing</b> = FAILING_NOW / In_the_past (red row)<br>
<b>Flags:</b> P pre-failure · O updated online · S performance · R error rate · C event count · K auto-keep · <b>Seagate:</b> raw values of 1, 7 and 195 are packed counters, not error counts · 188 holds three counters (summary shows the first)</div>`;
async function openSmart(serial,keepTab){
 SM.serial=serial;if(!keepTab)SM.tab='current';
 document.getElementById('mbox').innerHTML='<div class=muted>Loading…</div>';
 document.getElementById('smodal').classList.add('open');
 try{const r=await fetch('/api/smart-detail?serial='+encodeURIComponent(serial));SM.data=await r.json();}
 catch(e){SM.data={error:String(e)}}
 renderSmart();
}
function closeSmart(){document.getElementById('smodal').classList.remove('open');SM.serial=null}
function renderSmart(){
 const h=SM.data||{},box=document.getElementById('mbox');
 const closeBtn='<button data-close=1>✕ Close</button>';
 if(h.error){box.innerHTML=`<div style="display:flex;justify-content:space-between"><b>Serial ${esc(SM.serial)}</b>${closeBtn}</div><p class=bad>${esc(h.error)}</p>`;return}
 const b=h.before||{},l=h.latest||{},r=h.reports||{},c=CONN[SM.serial],nowL=c?'Current':'After (last reading)';
 const tab=(id,label)=>`<button class="${SM.tab===id?'on':''}" data-tab="${id}">${label}</button>`;
 let body;
 if(SM.tab==='before') body=snapHead(b,'Before')+attrTable(b.attrs);
 else if(SM.tab==='compare') body=`<div style="margin-bottom:8px">Before <b>${esc(b.time||'-')}</b> → ${nowL} <b>${esc(l.time||'-')}</b></div>`+cmpTable(b.attrs,l.attrs);
 else body=snapHead(l,nowL)+attrTable(l.attrs);
 box.innerHTML=`<div style="display:flex;justify-content:space-between;align-items:center;gap:10px"><h2 style="margin:0">S.M.A.R.T. values — ${esc(h.model||'?')}</h2>${closeBtn}</div>
 <div class=muted style="margin-top:4px">Serial <b>${esc(SM.serial)}</b> · ${gb(h.size||0)} · firmware ${esc(h.firmware||'?')} · ${c?`<span class=ok>connected (${esc(c)})</span>`:'<span class=warn>not connected</span>'} · first seen ${esc(h.first_seen||'-')} · last seen ${esc(h.last_seen||'-')}</div>
 <div class=tabs style="margin:12px 0">${tab('current',c?'Current':'After')}${tab('before','Before')}${tab('compare','Before vs '+(c?'current':'after'))} <button data-refresh=1>↻ Refresh</button></div>
 ${body}${SLEGEND}
 <div style="margin-top:8px">Full smartctl reports: ${r.before?`<a href="/reports/${encodeURIComponent(r.before)}" target=_blank>Before</a>`:'-'} · ${r.latest?`<a href="/reports/${encodeURIComponent(r.latest)}" target=_blank>Latest</a>`:'-'} · <a href="/smart-report.txt" target=_blank>📄 Final text report</a></div>`;
}
document.addEventListener('click',e=>{
 const t=e.target,sb=t.closest('button[data-smart]');
 if(sb){openSmart(sb.dataset.smart);return}
 if(t.id==='smodal'||t.closest('button[data-close]')){closeSmart();return}
 const tb=t.closest('button[data-tab]');if(tb){SM.tab=tb.dataset.tab;renderSmart();return}
 if(t.closest('button[data-refresh]')&&SM.serial)openSmart(SM.serial,true);
});
document.addEventListener('keydown',e=>{if(e.key==='Escape')closeSmart()});
async function tick(){
 const j=await (await fetch('/api/status')).json();
 document.getElementById('total').textContent=dur(j.total_seconds);
 document.getElementById('auto').textContent=j.auto_arm?'· auto-start on failing drives is ON':'';
 let h='';
 for(const [serial,d] of Object.entries(j.drives)){
  const sm=d.smart||{},e=d.errors||{},p=d.progress||0,active=d.mode&&d.mode!=='idle',tasks=j.tasksets[d.mode]||[];
  const st=d.status==='running'?'ok':['missing','blocked','error'].includes(d.status)?'bad':'warn';
  h+=`<div class=card>
  <div class=muted>Current Drive</div>
  <div class=big>${esc(d.model||'?')} <span class=muted>${esc(d.dev||'')}</span></div>
  <div class=muted>Serial ${esc(serial)} · ${gb(d.size||0)} · ${d.connected?'connected':'<b class=bad>not connected</b>'} · <b class=${st}>${esc(d.status)}</b> ${esc(d.message||'')}</div><br>
  <div class=muted>Current Task${active?` — ${MODES[d.mode]}${d.mode==='torture'?', cycle '+d.cycle:''}, step ${(d.task_index||0)+1} of ${tasks.length}`:''}</div>
  <div class=big>${active?esc(tasks[d.task_index]||'-'):'None (idle)'}</div>
  ${active?`<div class=bar><div style="width:${p.toFixed(2)}%"></div></div><div>${p.toFixed(2)}% · ${esc(d.speed_text||'')}</div>`:''}<br>
  <table>
  <tr><td>Time on this task</td><td>${active?dur(d.task_elapsed):'-'}</td></tr>
  <tr><td>Time on this drive (total)</td><td>${dur(d.drive_elapsed)}</td></tr>
  <tr><td>I/O errors read / write / verify</td><td class=${(e.read||e.write||e.verify)?'bad':''}>${e.read||0} / ${e.write||0} / ${e.verify||0}</td></tr>
  <tr><td>SMART health</td><td>${smartCell(sm)} <button data-smart="${esc(serial)}">🔍 Full table</button></td></tr>
  <tr><td>Reported uncorrect (187) / CRC (199)</td><td>${sm.reported_uncorrect??'?'} / ${sm.crc??'?'}</td></tr>
  <tr><td>Temperature / Power-on hours</td><td>${sm.temp??'?'}°C / ${sm.hours??'?'} h <span class=muted>(SMART read ${esc(sm.updated||'-')})</span></td></tr>
  </table>
  <div class=muted style="margin-top:8px">Recent steps</div><table>${(d.history||[]).slice(-5).reverse().map(x=>
   `<tr><td>${esc(x.finished)}</td><td>${esc(x.task)}</td><td>${dur(x.seconds)}</td><td class=${x.errors?'bad':''}>${x.errors} err</td></tr>`).join('')||'<tr><td class=muted>none yet</td></tr>'}</table>
  ${active&&(d.queue||[]).length?`<div style="margin-top:8px">Up next: <b>${d.queue.map(m=>esc(MODES[m]||m)).join(' → ')}</b></div>`:''}
  <div style="margin-top:8px">${active?btn(serial,'stop',(d.queue||[]).length?'Stop (clears queue)':'Stop')+queueBtns(serial,d):startBtns(serial)+btn(serial,'forget','Forget')}</div></div>`;
 }
 document.getElementById('drives').innerHTML=h||'<div class="card muted">No drives selected yet - pick one from the list below.</div>';
 let c='<tr><th>Device</th><th>Model</th><th>Serial</th><th>Size</th><th>Bus</th><th>SMART</th><th>Status / actions</th></tr>';
 for(const x of j.connected){
  let s;
  if(x.mode&&x.mode!=='idle') s=`<b class=bad>ACTIVE: ${MODES[x.mode]}</b>`;
  else if(x.reason) s=`<span class=muted>🔒 ${esc(x.reason)}</span>`;
  else s=(x.smart&&x.smart.suspect?'<span class=tag>looks like a failing drive</span><br>':'')+(x.members&&x.members.length?'<span class=tag>contains old data from '+esc(x.members.join(', '))+' - erased automatically</span><br>':'')+startBtns(x.serial);
  c+=`<tr><td>${esc(x.dev)}</td><td>${esc(x.model)}</td><td>${esc(x.serial)}</td><td>${gb(x.size)}</td><td>${esc(x.tran)}</td><td>${smartCell(x.smart)}${x.serial?` <button data-smart="${esc(x.serial)}" title="Full S.M.A.R.T. table">🔍</button>`:''}</td><td>${s}</td></tr>`;
 }
 document.getElementById('conn').innerHTML=c;
 document.getElementById('ev').textContent=j.events.join('\n');
 renderHist(j);
}
tick().catch(()=>{});setInterval(()=>tick().catch(()=>{}),2000);
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json"):
        b = (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if self.path == "/":
            return self.send(200, HTML, "text/html; charset=utf-8")
        if self.path.startswith("/reports/"):
            import urllib.parse
            name = urllib.parse.unquote(self.path[len("/reports/"):])
            p = os.path.join(LOG_DIR, name)
            if "/" in name or not name.startswith("smart_") or not name.endswith(".txt") or not os.path.isfile(p):
                return self.send(404, {"error": "report not found"})
            with open(p, errors="replace") as f:
                return self.send(200, f.read(), "text/plain; charset=utf-8")
        if self.path.startswith("/api/smart-detail"):
            import urllib.parse
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            h = hist_detail((q.get("serial") or [""])[0])
            if not h:
                return self.send(404, {"error": "no SMART history for that drive"})
            return self.send(200, h)
        if self.path.startswith("/smart-report.txt"):
            return self.send(200, hist_text(), "text/plain; charset=utf-8")
        if not self.path.startswith("/api/status"):
            return self.send(404, {"error": "not found"})
        disks = list_disks()
        with LOCK:
            conn = []
            for d in disks:
                ds = STATE["drives"].get(d["serial"]) if d["serial"] else None
                conn.append(dict(d, reason=why_not(d, disks, probe=(ds or {}).get("mode", "idle") == "idle"), smart=smart_lite(SMART.get(d["serial"], {})),
                                 mode=(ds or {}).get("mode")))
            drives = {s: dict(ds, history=ds.get("history", [])[-10:], smart=smart_lite(SMART.get(s, {})),
                              connected=any(x["serial"] == s for x in disks))
                      for s, ds in STATE["drives"].items()}
            body = json.dumps({"total_seconds": STATE.get("total_seconds", 0),
                               "tasksets": {m: [t[2] for t in ts] for m, ts in TASKSETS.items()},
                               "drives": drives, "connected": conn, "events": list(EVENTS)[:80],
                               "auto_arm": bool(CFG.get("auto_arm_smart_failing")), "history": hist_view()})
        self.send(200, body)

    def do_POST(self):
        if self.path != "/api/action":
            return self.send(404, {"ok": False, "error": "not found"})
        try:
            n = int(self.headers.get("Content-Length", 0))
            req = json.loads(self.rfile.read(min(n, 10000)) or "{}")
        except Exception:
            return self.send(400, {"ok": False, "error": "bad request"})
        if not hmac.compare_digest(str(req.get("password", "")), CFG["password"]):
            return self.send(403, {"ok": False, "error": "wrong password"})
        serial, action = str(req.get("serial", "")), req.get("action")
        if not serial or action not in ("torture", "wipe_quick", "wipe_full", "stop", "forget", "enqueue", "clear_queue"):
            return self.send(400, {"ok": False, "error": "unknown action"})

        if action in MODE_NAMES:
            disks = list_disks()
            d = next((x for x in disks if x["serial"] == serial), None)
            if not d:
                return self.send(409, {"ok": False, "error": "drive is not connected"})
            why = why_not(d, disks, probe=not (WORKERS.get(serial) and WORKERS[serial].is_alive()))
            if why:
                return self.send(409, {"ok": False, "error": "drive is locked: " + why})
            if str(req.get("confirm", "")).strip().upper() != serial[-4:].upper():
                return self.send(409, {"ok": False, "error": "confirmation did not match - nothing was done"})
            then = req.get("then") or []
            if not isinstance(then, list) or not valid_queue([action] + then):
                return self.send(400, {"ok": False, "error": "invalid queue (Torture test can only be last)"})
            start_action(serial, action, then)
            plan = " -> ".join(MODE_NAMES[m] for m in [action] + then)
            log(f"web UI: {plan} started on {d['dev']}", serial)
            return self.send(200, {"ok": True, "message": f"{plan} started on {d['dev']}"})

        if action in ("enqueue", "clear_queue"):
            with LOCK:
                ds = STATE["drives"].get(serial)
                cur = (ds or {}).get("mode", "idle")
                if cur not in MODE_NAMES:
                    return self.send(409, {"ok": False, "error": "nothing is running on this drive - just start the job"})
                if action == "clear_queue":
                    ds["queue"] = []
                    msg = "queue cleared"
                else:
                    m = req.get("mode")
                    q = list(ds.get("queue") or [])
                    if str(req.get("confirm", "")).strip().upper() != serial[-4:].upper():
                        return self.send(409, {"ok": False, "error": "confirmation did not match - nothing was done"})
                    if not valid_queue([cur] + q + [m]):
                        return self.send(409, {"ok": False, "error": "can't queue that - a Torture test never "
                                                                     "finishes, so nothing can run after it"})
                    ds["queue"] = q + [m]
                    msg = f"{MODE_NAMES[m]} added to queue"
            save_state()
            log(f"web UI: {msg}", serial)
            return self.send(200, {"ok": True, "message": msg})

        with LOCK:
            ds = STATE["drives"].get(serial)
            if not ds:
                return self.send(404, {"ok": False, "error": "unknown drive"})
            if action == "forget":
                w = WORKERS.get(serial)
                if ds.get("mode", "idle") != "idle" or (w and w.is_alive()):
                    return self.send(409, {"ok": False, "error": "stop it first"})
                del STATE["drives"][serial]
        if action == "stop":
            start_action(serial, "stop")
        else:
            save_state()
        log(f"web UI: {action}", serial)
        return self.send(200, {"ok": True, "message": f"{action} done"})


# ================================================================ main
def main():
    global CFG, TASKSETS
    if os.geteuid() != 0:
        sys.exit("Must run as root.")
    CFG = load_config()
    TASKSETS = build_tasksets()

    if "--list" in sys.argv:
        disks = list_disks()
        for d in disks:
            sm = read_smart(d["dev"]) if d["serial"] else {}
            flag = "SMART WARN" if sm.get("suspect") else ("SMART ok" if sm else "SMART ?")
            print(f"{d['dev']:<14}{d['size'] / 1e9:>7.0f}GB  {d['serial'] or '-':<22}"
                  f"{(d['model'] or '-')[:24]:<26}{flag:<12}{why_not(d, disks) or 'AVAILABLE'}")
        return

    # migrate v1 config ("targets") -> those drives keep torturing where they left off
    for s in CFG.get("targets", []):
        drive_state(s).setdefault("mode", "torture")
    for ds in STATE["drives"].values():
        ds.setdefault("mode", "idle")
        ds.setdefault("gen", 0)
        ds.setdefault("job_errors", 0)
        if ds["mode"] != "idle":
            ds["status"] = "resuming"
    save_state()

    try:
        with open(os.path.join(LOG_DIR, "events.log")) as f:
            for line in deque(f, maxlen=300):
                EVENTS.appendleft(line.rstrip())
    except FileNotFoundError:
        pass

    import_old_reports()
    backfill_attrs()
    fix_packed()
    signal.signal(signal.SIGTERM, lambda *a: STOP.set())
    signal.signal(signal.SIGINT, lambda *a: STOP.set())
    srv = ThreadingHTTPServer(("0.0.0.0", int(CFG["port"])), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    for fn in (ticker, smart_poller, manager):
        threading.Thread(target=fn, daemon=True).start()
    log(f"started - web UI on port {CFG['port']} (password is in {CONFIG_PATH})")

    while not STOP.is_set():
        STOP.wait(1)
    log("shutting down, saving state...")
    srv.shutdown()
    for w in list(WORKERS.values()):
        w.join(timeout=20)
    save_state()


if __name__ == "__main__":
    main()
