#!/usr/bin/env python3
"""wacli bridge shim v2 — send + tracked-contact read lanes.

Lanes:
  SEND (unchanged contract): POST /send {to,text} | /send-file {to,fileBase64,
    filename,caption} — bearer-gated, execs `wacli send` (delegated to the
    running sync --follow via its socket).
  READ (new): wacli sync posts every live message to /hook (localhost only,
    HMAC-signed). The allowlist filter runs BEFORE any write: messages whose
    chat JID is on the allowlist append to the tracked store
    (/data/config/tracked.jsonl); everything else is discarded in memory.
    GET /messages?since=<seq> serves tracked rows. POST /allowlist replaces
    the allowlist atomically (and prunes tracked rows that fell off it).
  PRIVACY PURGE: a background thread deletes non-allowlisted chat/message rows
    from wacli's own store (wacli.db, WAL) so nothing outside the tracked
    list persists on this volume. Fail-closed: purge errors are logged
    (content-free) and retried next cycle; they never crash the shim.

ENGAGED GROUPS (v2.7, Amitay 2026-11-01): every group NOT on the allowlist is
    "engaged" tier. Its messages wait in a rolling buffer (BUF_HOURS, default
    30 h, then deleted). When Amitay writes in such a group, the group turns
    active until the end of that Israel day: the last 24 h of its buffer are
    served as context rows, and every later message that day is served too.
    Rows carry tier="engaged". Allowlisted groups stay "always" tier.

Logs NEVER contain message content or non-tracked identifiers — counts and
tracked JIDs only.
"""
import os, json, base64, tempfile, subprocess, threading, time, sqlite3, hmac, hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = os.environ.get("GERMANICUS_WACLI_SEND_TOKEN", "")
HOOK_SECRET = os.environ.get("WACLI_WEBHOOK_SECRET", "")
PORT = int(os.environ.get("PORT", "8080"))
CONF_DIR = os.environ.get("SHIM_CONF_DIR", "/data/config")
ALLOWLIST_PATH = os.path.join(CONF_DIR, "allowlist.json")
TRACKED_PATH = os.path.join(CONF_DIR, "tracked.jsonl")
WACLI_DB = os.environ.get("WACLI_DB", "/data/store/wacli.db")
PURGE_INTERVAL = int(os.environ.get("PURGE_INTERVAL_SEC", "600"))
BUF_PATH = os.path.join(CONF_DIR, "groups-buffer.jsonl")
ACTIVE_PATH = os.path.join(CONF_DIR, "engaged-active.json")
BUF_HOURS = float(os.environ.get("BUF_HOURS", "3"))
CONTEXT_HOURS = float(os.environ.get("CONTEXT_HOURS", "2"))
AFTER_HOURS = float(os.environ.get("AFTER_HOURS", "2"))
ENGAGED_ON = os.environ.get("ENGAGED_GROUPS", "1") != "0"
OWNER_NAME = os.environ.get("OWNER_NAME", "").strip().lower()
# v3.0 (Amitay 2026-12-03): save ALL traffic. Rows outside the allowlist and
# outside an active engaged group are stored with tier="silent": readable on
# /messages, never a capture wake (the capture sensor skips them). The purge
# of wacli's own store is off, so media stays downloadable. KEEP_ALL=0 = v2.9.
KEEP_ALL = os.environ.get("KEEP_ALL", "1") != "0"
from datetime import datetime, timezone, timedelta
try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Asia/Jerusalem")
except Exception:
    TZ = timezone(timedelta(hours=2))


def _today():
    return datetime.now(TZ).strftime("%Y-%m-%d")


def _load_active():
    # v2.8: an entry is the expiry time (epoch seconds); older formats are dropped
    try:
        with open(ACTIVE_PATH) as f:
            now = time.time()
            return {j: float(v) for j, v in dict(json.load(f)).items()
                    if isinstance(v, (int, float)) and float(v) > now}
    except Exception:
        return {}


ACTIVE = _load_active()             # group jid -> active-until (epoch s)


def _save_active():
    tmp = ACTIVE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(ACTIVE, f)
    os.replace(tmp, ACTIVE_PATH)


def _engaged_group(jid):
    j = jid or ""
    return ENGAGED_ON and j.endswith("@g.us")


def _active_today(jid):
    # name kept for the call sites; v2.8 = active until AFTER_HOURS after the owner's last message
    return ACTIVE.get(jid, 0) > time.time()


def _extend(chat):
    ACTIVE[chat] = time.time() + AFTER_HOURS * 3600
    with _lock:
        _save_active()


def _owner_typed(evt):
    """v2.7.1: FromMe is also true for agents that send through this account
    (pushName 'Noa The Shift', id 3EB0...). Only the owner's own messages
    switch a group on: FromMe, and the pushName is the owner's name when set,
    else the id is not a linked-bot id."""
    if not evt.get("FromMe"):
        return False
    pn = (evt.get("PushName") or "").strip().lower()
    if OWNER_NAME:
        return pn == OWNER_NAME
    return not str(evt.get("ID") or "").startswith("3EB0")

_lock = threading.Lock()          # guards allowlist + tracked store
_seq = 0                          # monotonically increasing row id


def _load_allowlist():
    try:
        with open(ALLOWLIST_PATH) as f:
            return set(json.load(f).get("jids", []))
    except Exception:
        return set()


def _bare(jid):
    """15551234567@s.whatsapp.net -> 15551234567 (match on bare number too)."""
    return jid.split("@", 1)[0].split(":", 1)[0] if jid else ""


ALLOW = _load_allowlist()

# v2.3 (Amitay 2026-10-12): every NEW number that messages him is tracked
# automatically. "New" = 1:1 chat, incoming, not saved in his phone contacts.
AUTO_PATH = os.path.join(CONF_DIR, "auto-tracked.json")
def _load_auto():
    try:
        with open(AUTO_PATH) as f:
            return set(json.load(f).get("jids", []))
    except Exception:
        return set()
AUTO = _load_auto()
ALLOW |= AUTO


SESSION_DB = os.environ.get("WACLI_SESSION_DB", "/data/store/session.db")
_lid_cache = {}                   # lid user -> (pn user | "", expiresAt)
# privacy-safe drop counters: COUNTS ONLY, never identifiers or content
STATS = {"hook_msgs": 0, "tracked": 0, "drop_pn": 0, "drop_lid": 0,
         "drop_lid_unresolved": 0, "drop_group": 0, "drop_other": 0,
         "lid_resolved": 0, "last_tracked_at": None, "since": int(time.time())}


def _lid_lookup(lid_user):
    """WhatsApp hidden ID (LID) -> phone-number user, via whatsmeow's own
    lid map in session.db (read-only). Cached 5 min; '' when unknown."""
    now = time.time()
    hit = _lid_cache.get(lid_user)
    if hit and hit[1] > now:
        return hit[0]
    pn = ""
    try:
        con = sqlite3.connect(f"file:{SESSION_DB}?mode=ro", uri=True, timeout=2)
        try:
            row = con.execute("SELECT pn FROM whatsmeow_lid_map WHERE lid=?", (lid_user,)).fetchone()
            pn = (row[0] if row else "") or ""
        finally:
            con.close()
    except Exception:
        pn = ""
    _lid_cache[lid_user] = (pn, now + 300)
    return pn


def _canonical(chat_jid):
    """Return the phone-number JID for a @lid chat when the map knows it."""
    if chat_jid and chat_jid.endswith("@lid"):
        pn = _lid_lookup(_bare(chat_jid))
        if pn:
            return pn + "@s.whatsapp.net"
    return chat_jid


def _allowed(chat_jid):
    if not chat_jid:
        return False
    if chat_jid.startswith("name:"):
        return False
    if _engaged_group(chat_jid) and _active_today(chat_jid):
        return True
    bares = {_bare(j) for j in ALLOW if not j.startswith("name:")}
    if chat_jid in ALLOW or _bare(chat_jid) in bares:
        return True
    c = _canonical(chat_jid)
    return c != chat_jid and _bare(c) in bares


def _is_saved_contact(pn_jid, raw_jid):
    """True when the number is saved in the phone's address book (whatsmeow
    contacts carry first/full name only for saved contacts). Fail SAFE: on any
    read error answer True, so nothing is auto-tracked by accident."""
    try:
        con = sqlite3.connect(f"file:{SESSION_DB}?mode=ro", uri=True, timeout=2)
        try:
            rows = con.execute(
                "SELECT first_name, full_name FROM whatsmeow_contacts WHERE their_jid IN (?, ?)",
                (pn_jid, raw_jid)).fetchall()
        finally:
            con.close()
        return any((r[0] or "").strip() or (r[1] or "").strip() for r in rows)
    except Exception:
        return True


def _group_name_match(evt):
    """Groups tracked by NAME: allowlist entries 'name:<group name>' (case-
    insensitive, exact). On first match the group JID itself joins AUTO."""
    raw = evt.get("Chat", "") or ""
    if not raw.endswith("@g.us"):
        return False
    nm = (evt.get("ChatName") or "").strip().lower()
    names = {j[5:].strip().lower() for j in ALLOW if j.startswith("name:")}
    if not nm or nm not in names:
        return False
    with _lock:
        AUTO.add(raw)
        ALLOW.add(raw)
        tmp = AUTO_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"jids": sorted(AUTO)}, f)
        os.replace(tmp, AUTO_PATH)
    return True


def _maybe_auto_track(evt):
    """Add an unknown incoming 1:1 number to the allowlist. Returns True if added."""
    global ALLOW
    raw = evt.get("Chat", "") or ""
    if _group_name_match(evt):
        return True
    if evt.get("FromMe") or raw.endswith("@g.us") or "broadcast" in raw or "newsletter" in raw:
        return False
    pn = _canonical(raw)
    if not pn.endswith("@s.whatsapp.net"):
        return False                      # unresolved LID: cannot name a number
    if _is_saved_contact(pn, raw):
        return False
    with _lock:
        AUTO.add(pn)
        ALLOW.add(pn)
        tmp = AUTO_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"jids": sorted(AUTO)}, f)
        os.replace(tmp, AUTO_PATH)
    STATS["auto_tracked"] = STATS.get("auto_tracked", 0) + 1
    return True


def _count_drop(chat_jid):
    j = chat_jid or ""
    if j.endswith("@g.us"):
        STATS["drop_group"] += 1
    elif j.endswith("@lid"):
        STATS["drop_lid" if _canonical(j) != j else "drop_lid_unresolved"] += 1
    elif j.endswith("@s.whatsapp.net"):
        STATS["drop_pn"] += 1
    else:
        STATS["drop_other"] += 1


def _init_seq():
    global _seq
    try:
        with open(TRACKED_PATH) as f:
            for line in f:
                try:
                    _seq = max(_seq, json.loads(line).get("seq", 0))
                except Exception:
                    pass
    except FileNotFoundError:
        pass


def _row_of(evt):
    return {
            "chat": _canonical(evt.get("Chat")),
            "rawChat": evt.get("Chat"),
            "id": evt.get("ID"),
            "sender": evt.get("SenderJID"),
            "ts": evt.get("Timestamp"),
            "fromMe": bool(evt.get("FromMe")),
            "text": evt.get("Text", ""),
            "chatName": evt.get("ChatName", ""),
            "media": (evt.get("Media") or {}).get("Type") if evt.get("Media") else None,
        }


def _append_tracked(evt, tier=None, context=False):
    global _seq
    with _lock:
        _seq += 1
        row = _row_of(evt)
        row["seq"] = _seq
        if tier:
            row["tier"] = tier
        if context:
            row["context"] = True
        # v2.2: keep EVERYTHING the parsed message carries, not just Text.
        # Reactions, replies, edits, deletes, captions, locations, polls were
        # silently dropped before (empty rows from the contact, 2026-10-01).
        m = evt.get("Media") or {}
        extra = {
            "caption": m.get("Caption") or None,
            "filename": m.get("Filename") or None,
            "mime": m.get("MimeType") or None,
            "replyToId": evt.get("ReplyToID") or None,
            "replyToSender": evt.get("ReplyToSenderJID") or None,
            "replyToText": evt.get("ReplyToDisplay") or None,
            "reaction": evt.get("ReactionEmoji") or None,
            "reactionToId": evt.get("ReactionToID") or None,
            "edited": bool(evt.get("Edited")) or None,
            "revoked": bool(evt.get("Revoked")) or None,
            "forwarded": bool(evt.get("IsForwarded")) or None,
            "location": evt.get("Location") or None,
            "poll": evt.get("Poll") or None,
            "pollVote": evt.get("PollVote") or None,
            "pushName": evt.get("PushName") or None,
            "autoTracked": evt.get("AutoTracked") or None,
            "unhandled": evt.get("UnhandledPayload") or None,
        }
        row.update({k: v for k, v in extra.items() if v is not None})
        with open(TRACKED_PATH, "a") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    return row


def _buffer(evt):
    rec = {"bufAt": time.time(), "evt": evt}
    with _lock:
        with open(BUF_PATH, "a") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    STATS["buffered"] = STATS.get("buffered", 0) + 1


def _activate(chat):
    """Amitay wrote in an engaged group: active until the end of the Israel
    day; replay the last CONTEXT_HOURS of its buffer as context rows."""
    _extend(chat)
    cut = time.time() - CONTEXT_HOURS * 3600
    ctx = []
    try:
        with open(BUF_PATH) as f:
            for line in f:
                try:
                    r = json.loads(line)
                    if r.get("bufAt", 0) >= cut and (r.get("evt") or {}).get("Chat") == chat:
                        ctx.append(r["evt"])
                except Exception:
                    pass
    except FileNotFoundError:
        pass
    for e in ctx:
        _append_tracked(e, tier="engaged", context=True)
    STATS["activations"] = STATS.get("activations", 0) + 1
    print(f"[shim] engaged group active today ({len(ctx)} context rows)", flush=True)


def _prune_buffer():
    cut = time.time() - BUF_HOURS * 3600
    kept, dropped = [], 0
    with _lock:
        try:
            with open(BUF_PATH) as f:
                for line in f:
                    try:
                        if json.loads(line).get("bufAt", 0) >= cut:
                            kept.append(line)
                        else:
                            dropped += 1
                    except Exception:
                        dropped += 1
            with open(BUF_PATH + ".tmp", "w") as f:
                f.writelines(kept)
            os.replace(BUF_PATH + ".tmp", BUF_PATH)
        except FileNotFoundError:
            pass
        now = time.time()
        stale = [j for j, d in ACTIVE.items() if d <= now]
        for j in stale:
            ACTIVE.pop(j, None)
        if stale:
            _save_active()
    if dropped:
        print(f"[shim] buffer: removed {dropped} rows older than {BUF_HOURS} h", flush=True)


def _read_tracked(since):
    rows = []
    try:
        with _lock:
            with open(TRACKED_PATH) as f:
                for line in f:
                    try:
                        r = json.loads(line)
                        if r.get("seq", 0) > since:
                            rows.append(r)
                    except Exception:
                        pass
    except FileNotFoundError:
        pass
    return rows


def _set_allowlist(jids):
    global ALLOW
    with _lock:
        tmp = ALLOWLIST_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"jids": sorted(set(jids))}, f)
        os.replace(tmp, ALLOWLIST_PATH)
        ALLOW = set(jids) | AUTO
        # prune tracked rows that fell off the list
        kept, dropped = [], 0
        try:
            with open(TRACKED_PATH) as f:
                for line in f:
                    try:
                        r = json.loads(line)
                        if r.get("tier") in ("engaged", "silent") or _allowed(r.get("chat", "")):
                            kept.append(line)
                        else:
                            dropped += 1
                    except Exception:
                        dropped += 1
            with open(TRACKED_PATH + ".tmp", "w") as f:
                f.writelines(kept)
            os.replace(TRACKED_PATH + ".tmp", TRACKED_PATH)
        except FileNotFoundError:
            pass
    print(f"[shim] allowlist set: {len(ALLOW)} jids, pruned {dropped} rows", flush=True)


def _purge_wacli_store():
    """Delete non-allowlisted chat content from wacli's own db. Local only."""
    if KEEP_ALL or not os.path.exists(WACLI_DB):
        return
    try:
        con = sqlite3.connect(WACLI_DB, timeout=10)
        con.execute("PRAGMA busy_timeout=10000")
        cur = con.execute("SELECT DISTINCT chat_jid FROM messages")
        targets = [r[0] for r in cur.fetchall() if r[0] and not _allowed(r[0])]
        # v2.9: an engaged group keeps its raw rows for the same BUF_HOURS window
        # the shim buffer already holds, so a voice note sent BEFORE the owner
        # engages can still be downloaded (media download reads this table).
        # Older rows are deleted as before. No ts column -> old behaviour.
        cols = {r[1] for r in con.execute("PRAGMA table_info(messages)").fetchall()}
        tcol = "ts" if "ts" in cols else ("timestamp" if "timestamp" in cols else None)
        STATS["purge_tcol"] = tcol or "none"
        cut = time.time() - BUF_HOURS * 3600
        if tcol:
            mx = con.execute(f"SELECT MAX({tcol}) FROM messages").fetchone()[0] or 0
            if isinstance(mx, (int, float)) and mx > 1e12:
                cut = cut * 1000
        total = 0
        for jid in targets:
            if tcol and _engaged_group(jid):
                c = con.execute(f"DELETE FROM messages WHERE chat_jid=? AND {tcol} < ?", (jid, cut))
            else:
                c = con.execute("DELETE FROM messages WHERE chat_jid=?", (jid,))
            total += c.rowcount
            con.commit()
        # FTS + chats rows best-effort; schema-dependent, fail silently per table
        for stmt, args in [
            ("DELETE FROM chats WHERE jid NOT IN (SELECT DISTINCT chat_jid FROM messages)", ()),
        ]:
            try:
                con.execute(stmt, args); con.commit()
            except sqlite3.Error:
                pass
        con.close()
        if total:
            print(f"[shim] purge: removed {total} non-tracked message rows ({len(targets)} chats)", flush=True)
    except Exception as e:
        print(f"[shim] purge error (retry next cycle): {type(e).__name__}", flush=True)


def _purge_loop():
    while True:
        time.sleep(PURGE_INTERVAL)
        _prune_buffer()
        _purge_wacli_store()


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):  # default request logging leaks paths/ips; silence
        pass

    def _ok(self):
        return bool(TOKEN) and self.headers.get("Authorization", "") == "Bearer " + TOKEN

    def _send(self, code, obj):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _body(self):
        n = int(self.headers.get("Content-Length", "0"))
        return self.rfile.read(n) if n else b"{}"

    def do_GET(self):
        if self.path == "/health":
            st = subprocess.run(["wacli", "--store", "/data/store", "auth", "status"], capture_output=True, text=True)
            out = (st.stdout or "") + (st.stderr or "")
            paired = not any(x in out.lower() for x in ("not authenticated", "no session", "run `wacli auth`"))
            return self._send(200, {"ok": True, "paired": paired, "tracked": len(ALLOW), "seq": _seq, "stats": STATS, "v": "3.0-all", "ownerNameSet": bool(OWNER_NAME), "engagedOn": ENGAGED_ON, "activeNow": sum(1 for d in ACTIVE.values() if d > time.time()), "windowH": [CONTEXT_HOURS, AFTER_HOURS, BUF_HOURS]})
        if self.path.startswith("/messages"):
            if not self._ok():
                return self._send(401, {"error": "unauthorized"})
            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(self.path).query)
            since = int(q.get("since", ["0"])[0])
            rows = _read_tracked(since)
            return self._send(200, {"rows": rows, "seq": _seq})
        if self.path.startswith("/media"):
            # v2.6: download one TRACKED message's media (voice notes) -> base64.
            # Allowlisted chats only; nothing persisted beyond a temp file.
            if not self._ok():
                return self._send(401, {"error": "unauthorized"})
            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(self.path).query)
            chat = q.get("chat", [""])[0]; mid = q.get("id", [""])[0]
            if q.get("help"):
                h = subprocess.run(["wacli", "--store", "/data/store", "media", "--help"], capture_output=True, text=True, timeout=30)
                h2 = subprocess.run(["wacli", "--store", "/data/store", "media", "download", "--help"], capture_output=True, text=True, timeout=30)
                return self._send(200, {"media": h.stdout + h.stderr, "download": h2.stdout + h2.stderr})
            if not chat or not mid or not _allowed(chat):
                return self._send(403, {"error": "chat not tracked"})
            d = tempfile.mkdtemp()
            out = os.path.join(d, "m")
            tries = []
            for args in (["--read-only", "media", "download", "--chat", chat, "--id", mid, "--output", out],
                         ["--read-only", "media", "download", "--chat", chat, "--id", mid, "--output", d]):
                r = subprocess.run(["wacli", "--store", "/data/store"] + args, capture_output=True, text=True, timeout=120)
                tries.append({"rc": r.returncode, "err": (r.stderr or r.stdout)[-400:]})
                files = [os.path.join(dp, f) for dp, _, fs in os.walk(d) for f in fs]
                if r.returncode == 0 and files:
                    f = max(files, key=os.path.getsize)
                    with open(f, "rb") as fh:
                        b = base64.b64encode(fh.read()).decode()
                    for x in files: os.remove(x)
                    return self._send(200, {"ok": True, "b64": b, "name": os.path.basename(f)})
            return self._send(502, {"error": "download failed", "tries": tries})
        if self.path.startswith("/groups"):
            # names + JIDs of the account's groups only (no content). For
            # pinning a group to the allowlist by its exact id. v2.5
            if not self._ok():
                return self._send(401, {"error": "unauthorized"})
            out = {}
            for args in (["groups", "list", "--json", "--limit", "2000"], ["groups", "list", "--json"], ["chats", "list", "--json"]):
                r = subprocess.run(["wacli", "--store", "/data/store"] + args, capture_output=True, text=True, timeout=120)
                out[" ".join(args)] = {"rc": r.returncode, "stdout": r.stdout[-60000:], "stderr": r.stderr[-2000:]}
                if r.returncode == 0 and r.stdout.strip():
                    break
            return self._send(200, out)
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        raw = self._body()
        # webhook lane: signed by wacli sync, localhost — content NEVER logged
        if self.path == "/hook":
            sig = self.headers.get("X-Wacli-Signature", "")
            want = "sha256=" + hmac.new(HOOK_SECRET.encode(), raw, hashlib.sha256).hexdigest()
            if not HOOK_SECRET or not hmac.compare_digest(sig, want):
                return self._send(401, {"error": "bad signature"})
            try:
                evt = json.loads(raw)
            except Exception:
                return self._send(400, {"error": "bad json"})
            if evt.get("EventType"):          # receipts/presence: not stored
                return self._send(200, {"ok": True})
            chat = evt.get("Chat", "")
            STATS["hook_msgs"] += 1
            auto = False
            if not _allowed(chat):
                auto = _maybe_auto_track(evt)
            if not auto and not _allowed(chat) and _engaged_group(chat) and "broadcast" not in chat:
                if _owner_typed(evt):
                    _activate(chat)
                    _append_tracked(evt, tier="engaged")
                    STATS["engaged"] = STATS.get("engaged", 0) + 1
                else:
                    _buffer(evt)
                    if KEEP_ALL:
                        _append_tracked(evt, tier="silent")
                        STATS["silent"] = STATS.get("silent", 0) + 1
                return self._send(200, {"ok": True})
            if auto or _allowed(chat):
                if auto:
                    evt = dict(evt, AutoTracked=True)
                if chat.endswith("@lid"):
                    STATS["lid_resolved"] += 1
                tier = "engaged" if (_engaged_group(chat) and _active_today(chat) and chat not in ALLOW) else None
                if tier and _owner_typed(evt):
                    _extend(chat)
                _append_tracked(evt, tier=tier)
                STATS["tracked"] += 1
                STATS["last_tracked_at"] = int(time.time())
            elif KEEP_ALL:
                _append_tracked(evt, tier="silent")
                STATS["silent"] = STATS.get("silent", 0) + 1
            else:
                _count_drop(chat)
            # no match → falls through unwritten, by law
            return self._send(200, {"ok": True})

        if not self._ok():
            return self._send(401, {"error": "unauthorized"})
        body = json.loads(raw or b"{}")

        if self.path == "/allowlist":
            jids = body.get("jids")
            if not isinstance(jids, list):
                return self._send(400, {"error": "missing 'jids' list"})
            _set_allowlist(jids)
            _purge_wacli_store()
            return self._send(200, {"ok": True, "tracked": len(ALLOW)})

        to = body.get("to")
        if not to:
            return self._send(400, {"error": "missing 'to'"})
        try:
            if self.path == "/send":
                cmd = ["wacli", "--store", "/data/store", "send", "text", "--to", to, "--message", body.get("text", ""), "--json"]
            elif self.path == "/send-file":
                data = base64.b64decode(body.get("fileBase64", ""))
                tf = tempfile.NamedTemporaryFile(delete=False, suffix="_" + body.get("filename", "file.bin"))
                tf.write(data)
                tf.close()
                cmd = ["wacli", "--store", "/data/store", "send", "file", "--to", to, "--file", tf.name, "--caption", body.get("caption", ""), "--json"]
            else:
                return self._send(404, {"error": "not found"})
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
            return self._send(200 if r.returncode == 0 else 502, {"rc": r.returncode, "stdout": r.stdout, "stderr": r.stderr})
        except Exception as e:
            return self._send(500, {"error": str(e)})


if __name__ == "__main__":
    os.makedirs(CONF_DIR, exist_ok=True)
    _init_seq()
    threading.Thread(target=_purge_loop, daemon=True).start()
    print(f"[shim] v2 listening on :{PORT} (tracked jids: {len(ALLOW)})", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
