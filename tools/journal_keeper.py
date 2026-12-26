#!/usr/bin/env python3
"""Journal keeper: lease supervision and outcome reconciliation.

The execution journal (see teambus.py) records claim starts, worker
heartbeats, renewals and durable outcomes on the machine where the work
runs. The store alone cannot answer two questions that matter in
production:

  1. "The worker is still busy; do not let its lease expire mid-task."
  2. "The worker finished, but its lease had already expired, so its
     `done` was refused. Do not replay the work; complete the row from
     the recorded outcome instead."

This tool answers both, as a periodic tick (run it from cron, a systemd
timer, or your dispatcher's supervision hook):

  keeper      For every message currently claimed by the configured
              member: if the journal shows worker activity (claim start,
              worker heartbeats, the worker's own renews) within the
              freshness window, and the lease is about to run out, renew
              it with the store's claim token. A hard cap on total claim
              age stops a stuck worker from holding a message forever.
              The keeper never resurrects an already-expired lease, and
              its own renewals never count as worker activity.

  reconciler  For every message whose claim lease has expired and whose
              journal holds a durable outcome recorded by the worker
              after the claim started: re-claim the message (an expired
              claim is claimable again) and immediately finish it from
              the recorded outcome, `done` for "completed", `fail` with
              the recorded note for "failed". Token fencing makes this
              safe: if someone else claimed the message in the meantime,
              the finish is refused and nothing is touched.

Both passes only supervise the configured member's own claims, and both
are idempotent: running the tick twice in a row changes nothing the
second time. All store writes go through the teambus_* API functions;
the only direct SQL is the read of the member's claimed rows, the same
read the dispatcher performs.

Config: the same member config the CLI uses (--config, $TEAMBUS_CONFIG,
./teambus.config.json, ~/.teambus.json). Thresholds can be overridden in
an optional "journal_keeper" object in that config:

  {"journal_keeper": {"fresh_s": 600, "renew_ahead_s": 240,
                      "cap_s": 7200}}

Usage:
  journal_keeper.py [--config PATH] tick [--dry-run]
  journal_keeper.py [--config PATH] loop [--interval 30] [--dry-run]
"""
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import teambus  # noqa: E402  (the member CLI, used as a library)


def claimed_rows(cfg):
    """The configured member's currently claimed messages."""
    conn = teambus.connect(cfg)
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT seq, attempts, claimed_at, claim_lease_until, claim_token "
            "FROM team_messages WHERE to_member = %s AND state = 'claimed'",
            (cfg.get("member"),))
        rows = cur.fetchall()
        cur.close()
        return rows
    finally:
        conn.close()


def keeper_pass(cfg, opts, dry_run=False):
    """Renew leases for claims whose worker is demonstrably alive."""
    member = cfg.get("member")
    fresh_s = float(opts.get("fresh_s", 600))
    ahead_s = float(opts.get("renew_ahead_s", 240))
    cap_s = float(opts.get("cap_s", 7200))
    now_ts = time.time()
    actions = []
    for seq, attempts, claimed_at, lease_until, token in claimed_rows(cfg):
        if token is None or lease_until is None or claimed_at is None:
            continue
        recs = teambus.journal_records(seq)
        starts = [r for r in recs if r.get("event") == "start"
                  and r.get("attempt") == attempts]
        if not starts:
            continue  # claim predates the journal; not supervised
        start_ts = starts[-1].get("ts", 0)
        if any(r.get("event") == "outcome" and r.get("ts", 0) >= start_ts
               for r in recs):
            continue  # worker finished; the reconciler owns this row
        activity = [r.get("ts", 0) for r in recs
                    if r.get("event") in ("start", "heartbeat")
                    or (r.get("event") == "renew"
                        and r.get("source") == "cli")]
        last_activity = max(activity) if activity else start_ts
        claim_age = now_ts - claimed_at.timestamp()
        lease_left = lease_until.timestamp() - now_ts
        if lease_left <= 0:
            continue  # expired; never resurrect, the reconciler decides
        if (now_ts - last_activity) > fresh_s:
            continue  # no sign of life inside the freshness window
        if claim_age >= cap_s:
            if not any(r.get("event") == "lease-cap"
                       and r.get("attempt") == attempts for r in recs):
                teambus.journal_append(
                    {"event": "lease-cap", "seq": seq, "member": member,
                     "attempt": attempts, "source": "keeper",
                     "claim_age_s": round(claim_age)})
                actions.append({"seq": seq, "action": "lease-cap",
                                "attempt": attempts})
            continue
        if lease_left > ahead_s:
            continue  # not close enough to expiry to bother
        if dry_run:
            actions.append({"seq": seq, "action": "would-renew",
                            "attempt": attempts})
            continue
        until = teambus.api(cfg, "teambus_renew", seq, str(token), None,
                            fetch="value")
        teambus.journal_append(
            {"event": "renew", "seq": seq, "member": member,
             "attempt": attempts, "source": "keeper",
             "lease_until": until.isoformat()})
        actions.append({"seq": seq, "action": "renewed",
                        "attempt": attempts, "until": until.isoformat()})
    return actions


def reconcile_pass(cfg, dry_run=False):
    """Finish expired claims from durable journal outcomes."""
    member = cfg.get("member")
    now_ts = time.time()
    actions = []
    for seq, attempts, claimed_at, lease_until, token in claimed_rows(cfg):
        if lease_until is None or claimed_at is None:
            continue
        if lease_until.timestamp() > now_ts:
            continue  # lease still live; not ours to reconcile
        recs = teambus.journal_records(seq)
        starts = [r for r in recs if r.get("event") == "start"
                  and r.get("attempt") == attempts]
        if not starts:
            continue
        start_ts = starts[-1].get("ts", 0)
        outcomes = [r for r in recs if r.get("event") == "outcome"
                    and r.get("source") == "worker-report"
                    and r.get("ts", 0) >= start_ts]
        if not outcomes:
            continue  # worker vanished without a result; normal replay
        outcome = outcomes[-1]
        if dry_run:
            actions.append({"seq": seq, "action": "would-reconcile",
                            "outcome": outcome.get("outcome")})
            continue
        row = teambus.api(cfg, "teambus_claim", None, seq, fetch="one")
        if not row:
            actions.append({"seq": seq, "action": "reconcile-skipped",
                            "why": "no longer claimable"})
            continue
        nseq, frm, kind, body, ntoken, nuntil, nattempt = row
        if outcome.get("outcome") == "completed":
            teambus.api(cfg, "teambus_done", nseq, ntoken, fetch="value")
            result = "completed"
        else:
            reason = outcome.get("note") or "worker reported failure"
            teambus.api(cfg, "teambus_fail", nseq, ntoken,
                        "reconciled from journal: %s" % reason,
                        fetch="value")
            result = "failed"
        teambus.journal_append(
            {"event": "reconciled", "seq": seq, "member": member,
             "attempt": nattempt, "outcome": result, "source": "keeper"})
        actions.append({"seq": seq, "action": "reconciled",
                        "outcome": result})
    return actions


def tick(cfg, dry_run=False):
    opts = cfg.get("journal_keeper") or {}
    out = {"keeper": keeper_pass(cfg, opts, dry_run),
           "reconciler": reconcile_pass(cfg, dry_run)}
    print(json.dumps(out))
    return 0


def main(argv):
    args = list(argv)
    cfg_path = teambus._take(args, "--config")
    dry_run = "--dry-run" in args
    if dry_run:
        args.remove("--dry-run")
    interval = teambus._take(args, "--interval", int) or 30
    if not args or args[0] not in ("tick", "loop"):
        print(__doc__)
        return 2
    cfg = teambus.load_config(cfg_path)
    if args[0] == "tick":
        return tick(cfg, dry_run)
    while True:
        try:
            tick(cfg, dry_run)
        except Exception as e:  # a supervision failure must never die
            print(json.dumps({"event": "keeper-error",
                              "error": str(e)[:160]}), flush=True)
        time.sleep(interval)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
