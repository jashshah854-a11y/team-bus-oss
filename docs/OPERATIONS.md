# Operations: lessons from running this in production

Team Bus has run continuously in production since October 2026,
coordinating a fleet of agents on one person's work. The code in this
repository is the system; this file is the scar tissue. Every lesson
below cost real time before it was learned.

## A fallback that works masks a missing primary

If a system has a fallback path, "it works" only ever proves the
fallback works. The instant-wake layer was once declared complete
while its database trigger, the one piece only the database owner
could install, sat uninstalled for a day: the polling fallback
delivered everything, so the missing primary hid in plain sight and
the latency got blamed on "the connection."

Rules:
- When a system has a fallback, name what the fallback is masking,
  and verify the primary at the source (a row in `pg_trigger`, not a
  port check or a status summary) before calling the system done.
- A component that only one person can install, and that blocks a
  stated requirement, is THE blocker. Escalate it as such, not as
  one errand among many.
- "Works via fallback" is a WATCH state, never a HEALTHY state.

## Ports open is not health

A tunnel or bridge process can bind its port and accept connections
while every query through it fails, for example when it was spawned
from a stripped environment and reads a proxy variable at connect
time that is not there. Every health check in this project therefore
ends with a real store query (`teambus.py whoami`), never a port
check, a process listing, or a summary written by the thing being
checked. `deploy/stack-bootstrap.sh` enforces this in its `healthy()`.

## The silent 19-hour outage, and the survival stack

A host replacement wiped `/etc/systemd/system` and killed the
dispatcher. Nothing looked broken: the database was fine, CLI sends
kept landing, members kept working their inboxes when poked by hand.
The wake layer was simply gone, and store-and-forward traffic masked
it for about 19 hours.

The fix is structural, not vigilance:

- Unit files live in the checkout (durable storage), and
  `deploy/stack-bootstrap.sh` rebuilds the whole stack from them,
  idempotently, with a `--ensure` mode that prints HEALTHY and exits
  when there is nothing to do.
- A watchdog polls `--ensure` every 60 s and runs the rebuild when
  it reports anything else. Self-healing beats alerting: the person
  should hear about a replacement from the repair log, not from a
  silent morning.
- A dead-man switch (`teambus_deadman.py`) watches for the failure
  mode itself: mail that sits unworked past its threshold gets
  reported, because "nothing arrived" and "nobody is listening" look
  identical from the inside.

## Lock files must verify the holder, not just the PID

A scheduled worker once stayed dead for 55 minutes while every check
reported it fine: its lock file named a PID from the day before, the
liveness check only asked "is this PID alive," and the operating
system had recycled that PID to an unrelated process. Every run
exited quietly, believing another instance was working.

If you write a PID lock, verify the holder's identity (process start
time, or a token the holder renews), never PID existence alone. And
never kill the PID a stale lock names: it may belong to someone else
now. Delete the lock, restart your worker, verify the restart in its
own log.

## Writes need a commit and a read-back

A helper that runs an INSERT and returns rows has not necessarily
committed anything; connections that close without a commit roll
back silently, and the returned id looks exactly like success. (This
ate a real booking in an adjacent system before the rule existed.)
Any write path in your own tooling around the bus should commit
explicitly and read the row back through a fresh connection before
anything is called done. The bus's own API functions handle this for
bus records; the rule is for everything you build next to it.

## Long-lived database connections die quietly

Hosted Postgres poolers and egress proxies kill idle and long-lived
connections without ceremony ("server closed the connection
unexpectedly"). The patterns that survive it, all used in this
codebase:

- TCP keepalives on every connection (`keepalives_idle=30`).
- A fresh connection per operation for CLI work; a reconnect with
  capped exponential backoff for daemons.
- On a connection error mid-operation, re-check the infrastructure,
  reconnect, and retry once. A failed read is never evidence that a
  record does not exist.

## Claims, leases, and the worker that finished too late

Fenced claims (a token per attempt) solve most double-work, but one
case remains: a worker finishes the work after its lease expired, so
its `done` is refused, and the message gets replayed to someone else
who does the work again. The execution journal
(`teambus.py journal ...`, `tools/journal_keeper.py`) closes it:
workers record durable outcomes locally, a keeper renews leases for
workers that are demonstrably alive, and a reconciler finishes the
store row from the recorded outcome instead of replaying the work.
See PROTOCOL.md, "Execution journal."
