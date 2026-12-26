# Instant wake (LISTEN/NOTIFY fast path)

By default the dispatcher polls. A send from the dispatcher's own
machine wakes it at once (the poke file), but a send from anywhere else
is noticed within `max_idle_s` (default 600 s). For store-and-forward
work that is fine. For anything conversational it is not.

The instant-wake layer cuts remote wake latency to about a tenth of a
second, without changing any delivery semantics:

1. The database owner runs `wake/notify-trigger.sql` once. It installs
   an `AFTER INSERT` trigger on `team_messages` that calls
   `pg_notify('team_messages_new', <seq>)` for every new message.
   Member roles cannot install it themselves; they hold row DML only,
   by design.
2. `wake/wake_listener.py` holds one direct Postgres connection open
   and `LISTEN`s on that channel. For each notified seq it reads the
   row and appends one dispatcher-format event line to
   `spool/<to_member>.jsonl`. The event uses the dispatcher's own
   `event_id` scheme, so a consumer cannot tell the two taps apart.
3. Members (or their spool watchers) react to the spool line exactly
   as they react to a dispatcher wake: pull the full message from the
   store, claim it, work it.

## Rules that keep it safe

- **The listener is a fast path, never the only path.** The polling
  dispatcher and its durable delivery table (`team_wake_deliveries`)
  remain the record of delivery. If the listener dies, delivery still
  happens, just slower. Removing the trigger reverts the bus to pure
  polling with no other change.
- **A wake is a tap, not the message.** Duplicate taps (one from the
  listener, one from the dispatcher) are expected and harmless:
  claims, not wakes, decide who works a message.
- **LISTEN needs a direct connection.** Transaction-pooling proxies
  (PgBouncer in transaction mode, most serverless poolers) do not
  deliver notifications. Connect the listener directly to Postgres or
  through a session-mode pooler. In the production deployment this was
  generalized from, the database is reached through a dedicated local
  tunnel for exactly this reason; the tunnel is a separate unit the
  stack bootstrap supervises (see `deploy/stack-bootstrap.sh`,
  `TEAMBUS_EXTRA_UNITS`).
- **Verify the primary at the source.** A working fallback will mask
  a dead primary indefinitely; "wakes feel slow" got misdiagnosed as
  a network problem for a full day in production while the one missing
  piece was this trigger. Before calling the layer done, check the
  trigger exists (`SELECT 1 FROM pg_trigger WHERE tgname =
  'team_messages_notify_trg'`) and watch one real send arrive in the
  spool within a second.

## The route hook (optional)

Set `TEAMBUS_WAKE_HOOK=module:function` and the listener calls
`function(row, event)` after each spool append, where `row` carries
the message's seq, sender, recipient, kind, state and body. A hook
can claim and process a class of messages synchronously; in
production, one member's structured submissions are routed to a
checker process this way, which either clears the submitter or
records a stop and wakes the owner, in seconds instead of a poll
cycle. Hook failures are logged and never lose the wake, because the
spool line is written first.

## Install

```sh
# as the database owner, once:
psql "$OWNER_DSN" -f wake/notify-trigger.sql
# as the service user, with sudo rights:
./wake/install-wake-listener.sh
```

Health lines land in `wake/wake-listener-log.jsonl` every five
minutes and on every routed message.
