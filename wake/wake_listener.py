#!/usr/bin/env python3
"""Team Bus instant-wake listener.

The polling dispatcher notices a remote send within its idle cycle
(worst case `max_idle_s`, default 600 s). That is fine for
store-and-forward work and far too slow for a conversation. This
daemon closes the gap:

  - It holds ONE direct (non-pooler) Postgres connection open and
    LISTENs on the 'team_messages_new' channel. An AFTER INSERT
    trigger on team_messages (wake/notify-trigger.sql, installed by
    the database owner) pg_notify()s each new row's seq.
  - For each notified seq it reads the row and appends ONE
    dispatcher-format event line to spool/<to_member>.jsonl, in
    about a tenth of a second. The event is byte-for-byte the shape
    the dispatcher writes (same event_id scheme), so consumers
    cannot tell the two taps apart, and a duplicate tap from the
    dispatcher's own durable delivery pass is harmless: a wake is a
    tap on the shoulder, the store is the record, and claims decide
    who works.

The listener is additive and disposable. If it is down, the polling
dispatcher still delivers everything, just slower. Never let the
fast path become the only path: a fallback that works will happily
mask a dead primary for days (see docs/OPERATIONS.md).

Connection discipline:
  - LISTEN/NOTIFY does not survive transaction-pooling proxies
    (PgBouncer transaction mode, most serverless poolers). Connect
    directly to Postgres, or through a session-mode pooler, for the
    listening connection. The listener refuses nothing, but a
    pooled connection will simply never hear a notification.
  - TCP keepalives on, autocommit, reconnect with capped exponential
    backoff, health lines to wake-listener-log.jsonl (and stdout).
  - The connection uses any member config the CLI accepts
    (--config / $TEAMBUS_CONFIG / ./teambus.config.json /
    ~/.teambus.json). Credentials come from that config or the
    password file it names; nothing is printed or logged.

Optional route hook: set TEAMBUS_WAKE_HOOK to a dotted path
"module:function" and the function is called as
hook(row_dict, event_dict) after the spool append. A hook may claim
and process a message synchronously (the production deployment this
was generalized from routes one member's structured form dumps to a
checker process this way). Hook exceptions are logged, never fatal:
the spool line is already written, so the wake is never lost.

State: none. No replay on restart; anything missed while the daemon
was down is covered by the dispatcher's durable delivery table.

Usage:
  wake_listener.py [--config PATH] [--spool-dir DIR]
"""
import importlib
import json
import os
import select
import sys
import time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import teambus  # noqa: E402

CHANNEL = "team_messages_new"
SPOOL_DIR = os.path.join(os.path.dirname(HERE), "spool")
LOG_PATH = os.path.join(HERE, "wake-listener-log.jsonl")
HEALTH_EVERY_S = 300


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def log(record):
    record = dict(record)
    record.setdefault("ts", now_iso())
    line = json.dumps(record)
    try:
        with open(LOG_PATH, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass
    print(line, flush=True)


def load_hook():
    spec = os.environ.get("TEAMBUS_WAKE_HOOK")
    if not spec:
        return None
    mod_name, _, fn_name = spec.partition(":")
    mod = importlib.import_module(mod_name)
    return getattr(mod, fn_name)


def connect_listen(cfg):
    """One direct connection, LISTENing. Never through a pooler."""
    conn = teambus._connect_once(cfg)
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute("LISTEN %s" % CHANNEL)
    cur.close()
    return conn


def fetch_row(cfg, seq):
    conn = teambus.connect(cfg)
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT seq, from_member, to_member, kind, state, attempts, "
            "releases, body, created_at FROM team_messages WHERE seq = %s",
            (seq,))
        row = cur.fetchone()
        cur.close()
        return row
    finally:
        conn.close()


def spool_append(member, event, spool_dir):
    os.makedirs(spool_dir, exist_ok=True)
    path = os.path.join(spool_dir, member + ".jsonl")
    with open(path, "a") as f:
        f.write(json.dumps(event, default=str) + "\n")


def build_event(row, detected_at):
    seq, frm, to, kind, state, attempts, releases, body, created = row
    variant = "%s:%s:%s" % (state, attempts, releases)
    return {
        "event_id": "message:%s:%s" % (seq, variant),
        "event": "message",
        "ref": seq,
        "attempt": attempts + 1,
        "detected_at": detected_at,
        "from": frm,
        "to": to,
        "kind": kind,
        "state": state,
        "variant": variant,
        "preview": (body or "")[:200],
        "posted_at": created.isoformat() if created else None,
        "dispatched_at": now_iso(),
    }


def route(cfg, seq, hook, spool_dir):
    row = fetch_row(cfg, seq)
    if row is None:
        return "missing"
    event = build_event(row, now_iso())
    spool_append(row[2], event, spool_dir)
    if hook is not None:
        try:
            hook({"seq": row[0], "from_member": row[1], "to_member": row[2],
                  "kind": row[3], "state": row[4], "body": row[6]}, event)
        except Exception as e:
            log({"event": "hook-error", "seq": seq, "error": str(e)[:160]})
    return "spooled:%s" % row[2]


def run(cfg, spool_dir):
    hook = load_hook()
    backoff = 1
    last_health = 0
    conn = None
    log({"event": "wake-listener-start", "channel": CHANNEL,
         "hook": bool(hook)})
    while True:
        try:
            if conn is None or conn.closed:
                conn = connect_listen(cfg)
                backoff = 1
                log({"event": "listening", "channel": CHANNEL})
            ready = select.select([conn], [], [], 5)
            if ready and ready[0]:
                conn.poll()
                while conn.notifies:
                    note = conn.notifies.pop(0)
                    try:
                        seq = int(note.payload)
                    except (TypeError, ValueError):
                        continue
                    outcome = route(cfg, seq, hook, spool_dir)
                    log({"event": "routed", "seq": seq, "outcome": outcome})
            now = time.monotonic()
            if now - last_health >= HEALTH_EVERY_S:
                last_health = now
                cur = conn.cursor()
                cur.execute("SELECT 1")
                cur.close()
                log({"event": "health", "ok": True})
        except KeyboardInterrupt:
            log({"event": "wake-listener-stop"})
            return 0
        except Exception as e:
            log({"event": "reconnect", "error": str(e)[:160],
                 "backoff_s": backoff})
            try:
                if conn is not None:
                    conn.close()
            except Exception:
                pass
            conn = None
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)


def main(argv):
    args = list(argv)
    cfg_path = teambus._take(args, "--config")
    spool_dir = teambus._take(args, "--spool-dir") or SPOOL_DIR
    cfg = teambus.load_config(cfg_path)
    return run(cfg, spool_dir)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
