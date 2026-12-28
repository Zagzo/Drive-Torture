#!/usr/bin/env python3
"""
Drive Torture -> Discord notifier. Runs alongside drive_torture.py (no changes to it needed).
  sudo python3 notifier.py          run (normally via systemd)
  sudo python3 notifier.py --test   send a test message and exit
"""
import json, os, signal, socket, sys, threading, time, traceback, urllib.error, urllib.request
from collections import deque

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE, "config.json")
MARKER = os.path.join(BASE, ".notifier_clean_stop")
HOST = socket.gethostname()

DEFAULTS = {"port": 8088, "discord_webhook": "", "discord_mention": "", "notify_ui_url": "",
            "notify_each_step": True, "notify_summary_hours": 12, "notify_stall_minutes": 15,
            "notify_temp_c": 55, "notify_poll_seconds": 15}
RED, ORANGE, YELLOW, GREEN, BLUE, GREY = 0xE0482C, 0xF08C00, 0xF0C040, 0x3BA55D, 0x5865F2, 0x808080
MODES = {"torture": "Torture test", "wipe_quick": "Quick wipe", "wipe_full": "Full wipe"}
SMART_KEYS = [("realloc", "Reallocated (5)"), ("pending", "Pending (197)"),
              ("uncorrect", "Offline uncorrectable (198)"), ("reported_uncorrect", "Reported uncorrect (187)")]

CFG = dict(DEFAULTS)
try:
    with open(CONFIG_PATH) as f:
        CFG.update(json.load(f))
except FileNotFoundError:
    pass


# ================================================================ formatting
def dur(s):
    s = int(s or 0)
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    return (f"{d}d " if d else "") + f"{h}h {s // 60}m"


def size(b):
    b = b or 0
    return f"{b / 1e12:.1f} TB" if b >= 1e12 else f"{b / 1e9:.0f} GB"


def errs(d):
    e = d.get("errors") or {}
    return sum(int(e.get(k) or 0) for k in ("read", "write", "verify"))


def rwv(d):
    e = d.get("errors") or {}
    return f"{e.get('read', 0)} / {e.get('write', 0)} / {e.get('verify', 0)}"


def smart_short(sm):
    if not sm:
        return "SMART: not read yet"
    h = {False: "**FAILED**", True: "PASSED"}.get(sm.get("passed"), "?")
    return (f"SMART {h} · realloc {sm.get('realloc', '?')} · pending {sm.get('pending', '?')} · "
            f"uncorr {sm.get('uncorrect', '?')} · {sm.get('temp', '?')}°C")


def task_label(j, d):
    ts = j.get("tasksets", {}).get(d.get("mode"), [])
    i = d.get("task_index", 0)
    return ts[i] if 0 <= i < len(ts) else "-"


def fill_info(j, s, d):
    """Job state is filled in a moment after a job starts - fall back to the
    connected-drives list, then the SMART history, for model / device / size."""
    d = dict(d)
    c = next((x for x in j.get("connected", []) if x.get("serial") == s), None) or {}
    h = (j.get("history") or {}).get(s) or {}
    d["model"] = d.get("model") or c.get("model") or h.get("model")
    d["dev"] = d.get("dev") or c.get("dev") or h.get("last_dev")
    d["size"] = d.get("size") or c.get("size") or h.get("size") or 0
    return d


def drive_line(j, s, d):
    d = fill_info(j, s, d)
    mode = d.get("mode", "idle")
    if mode in MODES:
        n = len(j.get("tasksets", {}).get(mode, []))
        head = (MODES[mode] + (f" · cycle {d.get('cycle')}" if mode == "torture" else "")
                + f" · step {d.get('task_index', 0) + 1}/{n} · {d.get('status')}")
        cur = f"{task_label(j, d)} — {d.get('progress', 0):.1f}% {d.get('speed_text') or ''}"
    else:
        head, cur = "Idle", d.get("message") or ""
    return (f"{d.get('model') or '?'} · {s}",
            f"{head}\n{cur}\nErrors r/w/v: {rwv(d)}\n{smart_short(d.get('smart'))}\n"
            f"Time on drive: {dur(d.get('drive_elapsed'))}")


# ================================================================ Discord
def make_embed(title, desc="", color=BLUE, fields=None, inline=True):
    e = {"title": title[:256], "description": desc[:3500], "color": color,
         "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
         "footer": {"text": f"Drive Torture · {HOST}"}}
    if CFG.get("notify_ui_url"):
        e["url"] = CFG["notify_ui_url"]
    if fields:
        e["fields"] = [{"name": str(n)[:256], "value": (str(v) or "-")[:1024], "inline": inline}
                       for n, v in fields[:25]]
    return e


def post_now(embeds, ping=False):
    payload = {"username": "Drive Torture", "embeds": embeds,
               "allowed_mentions": {"parse": ["users", "roles", "everyone"]}}
    if ping and CFG.get("discord_mention"):
        payload["content"] = CFG["discord_mention"]
    req = urllib.request.Request(
        CFG["discord_webhook"], data=json.dumps(payload).encode(), method="POST",
        headers={"Content-Type": "application/json",
                 "User-Agent": "DriveTorture-Notifier/1.0"})   # Discord blocks Python's default UA
    urllib.request.urlopen(req, timeout=20).close()


QUEUE = deque(maxlen=200)
QCOND = threading.Condition()


def notify(title, desc="", color=BLUE, fields=None, ping=False, inline=True):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), "notify:", title, flush=True)
    with QCOND:
        QUEUE.append((make_embed(title, desc, color, fields, inline), ping))
        QCOND.notify()


def requeue(batch):
    with QCOND:
        for item in reversed(batch):
            QUEUE.appendleft(item)


def sender():
    backoff = 5
    while True:
        with QCOND:
            while not QUEUE:
                QCOND.wait()
            batch = [QUEUE.popleft() for _ in range(min(10, len(QUEUE)))]   # up to 10 embeds/message
        wait = 1.5
        try:
            post_now([e for e, _ in batch], any(p for _, p in batch))
            backoff = 5
        except urllib.error.HTTPError as e:
            body = e.read()[:500]
            if e.code == 429:                       # rate limited - wait as told
                try:
                    wait = float(json.loads(body).get("retry_after", 5)) + 0.5
                except Exception:
                    wait = 5
                requeue(batch)
            elif 400 <= e.code < 500:
                print(f"Discord rejected message (HTTP {e.code}): {body!r} - dropped", flush=True)
            else:
                requeue(batch)
                wait, backoff = backoff, min(backoff * 2, 300)
        except Exception as e:                      # network down etc. - keep and retry
            print(f"Discord unreachable ({e}) - retrying in {backoff}s", flush=True)
            requeue(batch)
            wait, backoff = backoff, min(backoff * 2, 300)
        time.sleep(wait)


# ================================================================ watcher
def next_mark(n):
    m = 1
    while m <= n:
        m *= 10
    return m


def hkey(h):
    return (h.get("finished"), h.get("task"), h.get("cycle"))


def uptime():
    try:
        with open("/proc/uptime") as f:
            return float(f.read().split()[0])
    except Exception:
        return 1e9


class Watcher:
    def __init__(self):
        self.prev = None
        self.status, self.smart_base, self.health = {}, {}, {}
        self.err_mark, self.cycle_err, self.stall = {}, {}, {}
        self.flaps, self.cooldown, self.hot = {}, {}, set()
        self.known_conn, self.new_seen = set(), {}
        self.down_since, self.down_alerted = None, False
        self.last_summary = time.time()

    def cool(self, key, minutes):
        now = time.time()
        if now - self.cooldown.get(key, 0) < minutes * 60:
            return False
        self.cooldown[key] = now
        return True

    def conn_ok(self, s, nm):
        q = self.flaps.setdefault(s, deque())
        now = time.time()
        q.append(now)
        while now - q[0] > 3600:
            q.popleft()
        if len(q) == 7:
            notify("📶 Drive keeps dropping off",
                   f"**{nm}** disconnected/reconnected {len(q)} times in the last hour. "
                   "Muting connect/disconnect alerts for it until it settles.", ORANGE, ping=True)
        return len(q) < 7

    def seed_drive(self, s, d):
        sm = d.get("smart") or {}
        self.smart_base[s] = {k: sm[k] for k, _ in SMART_KEYS if sm.get(k) is not None}
        if sm.get("passed") is not None:
            self.health[s] = sm["passed"]
        if (sm.get("temp") or 0) >= CFG["notify_temp_c"]:
            self.hot.add(s)
        self.status[s] = d.get("status")
        self.err_mark[s] = next_mark(errs(d))
        self.cycle_err[s] = errs(d)

    def poll(self):
        now = time.time()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{CFG['port']}/api/status", timeout=15) as r:
                j = json.load(r)
        except Exception as e:
            self.down_since = self.down_since or now
            if not self.down_alerted and now - self.down_since > 120:
                notify("🛑 Drive Torture is not responding",
                       f"Web API unreachable for {dur(now - self.down_since)}: `{e}`\n"
                       "Check with `sudo systemctl status drive-torture`", RED, ping=True)
                self.down_alerted = True
            return
        if self.down_alerted:
            notify("✅ Drive Torture is responding again", color=GREEN)
        self.down_since, self.down_alerted = None, False

        if self.prev is None:
            for s, d in j["drives"].items():
                self.seed_drive(s, d)
            self.known_conn = {x["serial"] for x in j["connected"] if x.get("serial")}
            self.startup(j)
        else:
            for s, d in j["drives"].items():
                self.check_drive(j, s, d, self.prev["drives"].get(s), now)
            self.check_new_drives(j, now)
            hrs = CFG["notify_summary_hours"]
            if hrs and now - self.last_summary >= hrs * 3600:
                self.summary(j)
                self.last_summary = now
        self.prev = j

    def check_drive(self, j, s, d, p, now):
        if p is None:
            self.seed_drive(s, d)
        d = fill_info(j, s, d)
        nm = f"{d.get('model') or '?'} · {s}"
        task = task_label(j, d)
        mode, pmode = d.get("mode", "idle"), (p or {}).get("mode", "idle")

        # --- job finished (also fires when a queued job takes over)
        ld, pld = d.get("last_done"), (p or {}).get("last_done")
        if p is not None and ld and ld != pld:
            nxt = f"\nNext in queue: **{MODES[mode]}** (starting automatically)" if mode in MODES else ""
            notify(f"✅ {MODES.get(ld.get('mode'), ld.get('mode'))} finished",
                   f"**{nm}** — {ld.get('errors', 0)} errors{nxt}", ORANGE if ld.get("errors") else GREEN,
                   [("Errors r/w/v (all time)", rwv(d)), ("SMART", smart_short(d.get("smart")))])

        # --- job started / stopped
        if mode != pmode:
            if mode in MODES:
                q = d.get("queue") or []
                then = ("\nThen: " + " → ".join(MODES.get(m, m) for m in q)) if q else ""
                notify(f"▶ {MODES[mode]} started",
                       f"**{nm}** on {d.get('dev') or '?'} ({size(d.get('size'))}){then}",
                       BLUE, [("SMART", smart_short(d.get("smart")))])
                self.cycle_err[s] = errs(d)
            elif pmode in MODES and d.get("status") != "done":
                notify(f"⏹ {MODES[pmode]} stopped", f"**{nm}** — {d.get('message') or ''}", GREY)

        # --- status changes while a job is active
        st, pst = d.get("status"), self.status.get(s)
        if st not in ("resuming", "queued") and st != pst:
            if mode in MODES:
                if st == "missing":
                    if self.conn_ok(s, nm):
                        notify("🔌 Drive disconnected", f"**{nm}** dropped off during *{task}*.\n"
                               "It will resume automatically if it comes back.", RED, ping=True)
                elif st == "blocked":
                    notify("🔒 Drive blocked", f"**{nm}**: {d.get('message')}", ORANGE, ping=True)
                elif st == "error":
                    if self.cool(f"err:{s}", 30):
                        notify("⚠ Task error", f"**{nm}** during *{task}*:\n`{d.get('message')}`", ORANGE)
                elif st == "running" and pst in ("missing", "blocked"):
                    if self.conn_ok(s, nm):
                        notify("🔁 Drive is back — resuming",
                               f"**{nm}** on {d.get('dev')}: *{task}* at {d.get('progress', 0):.2f}%", GREEN)
            self.status[s] = st

        # --- finished steps
        if p is not None and CFG["notify_each_step"]:
            old = {hkey(h) for h in p.get("history", [])}
            for h in d.get("history", []):
                if hkey(h) not in old:
                    notify(f"✔ Step done: {h.get('task')}", f"**{nm}**", ORANGE if h.get("errors") else GREEN,
                           [("Took", dur(h.get("seconds"))), ("Errors in step", h.get("errors", 0)),
                            ("Cycle", h.get("cycle"))])

        # --- torture cycle completed
        if mode == "torture" and p is not None and d.get("cycle", 1) > p.get("cycle", 1):
            ce = errs(d) - self.cycle_err.get(s, errs(d))
            notify(f"🔄 Cycle {p.get('cycle')} complete", f"**{nm}** — starting cycle {d.get('cycle')}",
                   ORANGE if ce else GREEN,
                   [("Errors this cycle", ce), ("Total errors r/w/v", rwv(d)),
                    ("Time on drive", dur(d.get("drive_elapsed"))), ("SMART", smart_short(d.get("smart")))])
            self.cycle_err[s] = errs(d)

        # --- I/O error milestones: 1, 10, 100, 1000...
        n = errs(d)
        mark = self.err_mark.get(s, 1)
        if n >= mark:
            notify(f"❗ I/O errors: {n}", f"**{nm}** — read / write / verify: {rwv(d)}\nDuring: *{task}*",
                   RED, ping=(mark == 1))
            self.err_mark[s] = next_mark(n)

        # --- SMART
        sm = d.get("smart") or {}
        cur = {k: sm[k] for k, _ in SMART_KEYS if sm.get(k) is not None}
        base = self.smart_base.setdefault(s, {})
        ups = [(lab, f"{base[k]} → **{cur[k]}** (+{cur[k] - base[k]})")
               for k, lab in SMART_KEYS if k in cur and base.get(k) is not None and cur[k] > base[k]]
        if not ups or self.cool(f"smart:{s}", 60):
            if ups:
                notify("📈 SMART bad-sector counters went up", f"**{nm}** — {smart_short(sm)}", ORANGE, ups)
            base.update(cur)
        if sm.get("passed") is False and self.health.get(s) is True:
            notify("💀 SMART overall health: FAILED",
                   f"**{nm}** now reports FAILED. Strong RMA evidence — grab the latest report from "
                   "`/opt/drive-torture/logs/` and run the manufacturer's tool for a fail code.", RED, ping=True)
        if sm.get("passed") is not None:
            self.health[s] = sm["passed"]
        t, lim = sm.get("temp"), CFG["notify_temp_c"]
        if t is not None:
            if t >= lim and s not in self.hot:
                self.hot.add(s)
                notify("🌡 Drive running hot", f"**{nm}** is at **{t}°C** (alert at {lim}°C). "
                       "Point a fan at it.", YELLOW)
            elif t <= lim - 3:
                self.hot.discard(s)

        # --- stall detection (skipped during the SMART self-test, which updates slowly)
        lim = CFG["notify_stall_minutes"]
        if lim and mode in MODES and st == "running" and "self-test" not in task:
            fp = (mode, d.get("cycle"), d.get("task_index"), d.get("progress"), d.get("offset"))
            stl = self.stall.get(s)
            if not stl or stl[0] != fp:
                if stl and stl[2]:
                    notify("▶ Progress resumed", f"**{nm}** is moving again on *{task}*.", GREEN)
                self.stall[s] = [fp, now, False]
            elif not stl[2] and now - stl[1] >= lim * 60:
                notify("🧊 No progress — drive may be hung",
                       f"**{nm}** hasn't moved for {dur(now - stl[1])} on *{task}* "
                       f"({d.get('progress', 0):.2f}%). Linux is probably retrying a dying sector, "
                       "or the drive has locked up.", RED, ping=True)
                stl[2] = True
        else:
            self.stall.pop(s, None)

    def check_new_drives(self, j, now):
        seen = set()
        for x in j["connected"]:
            s = x.get("serial")
            if not s:
                continue
            seen.add(s)
            if s in self.known_conn:
                continue
            sm = x.get("smart") or {}
            first = self.new_seen.setdefault(s, now)
            if not sm and now - first < 60:          # give SMART a moment to be read
                seen.discard(s)
                continue
            self.new_seen.pop(s, None)
            if s in j["drives"] or x.get("reason"):
                continue
            bad = sm.get("suspect")
            notify("💽 New drive connected",
                   f"**{x.get('model') or '?'} · {s}** on {x.get('dev')} ({size(x.get('size'))})\n"
                   + ("⚠ **SMART shows problems — looks like a failing drive.**\n" if bad else "")
                   + "Open the web UI to start a job.", YELLOW if bad else BLUE, [("SMART", smart_short(sm))])
        self.known_conn = seen

    def startup(self, j):
        clean = os.path.exists(MARKER)
        if clean:
            os.remove(MARKER)
        active = [(s, d) for s, d in j["drives"].items() if d.get("mode") in MODES]
        fresh_boot = uptime() < 900
        if fresh_boot and not clean:
            title, color, ping = "⚡ ZimaBoard is back after an unexpected shutdown", ORANGE, True
            desc = "No clean shutdown was recorded — probably a power cut or crash."
        elif fresh_boot:
            title, color, ping, desc = "🔄 ZimaBoard rebooted", BLUE, False, "Clean shutdown and restart."
        else:
            title, color, ping, desc = "🔔 Notifier started", BLUE, False, ""
        desc += f"\n{len(active)} active job(s), resuming automatically." if active else "\nNo active jobs."
        notify(title, desc.strip(), color, [drive_line(j, s, d) for s, d in active], ping, inline=False)

    def summary(self, j):
        act = [(s, d) for s, d in j["drives"].items() if d.get("mode") in MODES]
        if act:
            notify("📊 Status summary", f"Total run time: {dur(j.get('total_seconds'))}", BLUE,
                   [drive_line(j, s, d) for s, d in act], inline=False)


# ================================================================ main
def on_term(*_):
    try:
        open(MARKER, "w").close()          # lets the next start tell "reboot" from "power cut"
        post_now([make_embed("⏻ Notifier stopping", "System shutdown/reboot or service restart. "
                             "Jobs resume automatically when it's back.", GREY)])
    except Exception:
        pass
    sys.exit(0)


def main():
    if not str(CFG.get("discord_webhook", "")).startswith("https://"):
        sys.exit(f'Put your Discord webhook URL in {CONFIG_PATH} as "discord_webhook".')
    if "--test" in sys.argv:
        try:
            post_now([make_embed("✅ Test notification", f"Drive Torture on **{HOST}** can post here.", GREEN)],
                     ping=True)
            print("Sent - check Discord.")
        except urllib.error.HTTPError as e:
            print(f"Discord returned HTTP {e.code}: {e.read()[:300].decode(errors='replace')}")
            print("404 = wrong/deleted webhook URL · 401/403 = bad token in URL · 400 = bad mention format")
        except Exception as e:
            print(f"Could not reach Discord: {e}")
        return
    signal.signal(signal.SIGTERM, on_term)
    threading.Thread(target=sender, daemon=True).start()
    w = Watcher()
    while True:
        try:
            w.poll()
        except Exception:
            traceback.print_exc()
        time.sleep(CFG["notify_poll_seconds"])


if __name__ == "__main__":
    main()
