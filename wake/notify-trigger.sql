-- ============================================================
-- Team Bus INSTANT WAKE: insert notification trigger.
-- Run ONCE as the database owner. The member roles cannot install
-- this themselves: they hold row DML only (see grants.sql), so
-- CREATE FUNCTION / CREATE TRIGGER fail for them by design. This
-- file is the one-paste unblock, the same pattern as the rest of
-- the owner-run install.
--
-- What it does: every INSERT into public.team_messages fires
-- pg_notify('team_messages_new', <new seq as text>) AFTER INSERT.
-- The wake listener (wake/wake_listener.py) holds ONE direct
-- (non-pooler) connection open, LISTENs on that channel, and routes
-- each new message to the recipient's spool file in about a tenth
-- of a second instead of waiting for the polling dispatcher.
--
-- The polling dispatcher stays in place as the fallback and the
-- record of delivery; the listener is additive. Removing this
-- trigger reverts the bus to exactly the polling behavior.
-- Idempotent: safe to run again.
--
-- Removal (owner):
--   DROP TRIGGER IF EXISTS team_messages_notify_trg ON public.team_messages;
--   DROP FUNCTION IF EXISTS public.team_messages_notify();
-- ============================================================

CREATE OR REPLACE FUNCTION public.team_messages_notify() RETURNS trigger AS $f$
BEGIN
  PERFORM pg_notify('team_messages_new', NEW.seq::text);
  RETURN NEW;
END;
$f$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS team_messages_notify_trg ON public.team_messages;
CREATE TRIGGER team_messages_notify_trg
  AFTER INSERT ON public.team_messages
  FOR EACH ROW EXECUTE FUNCTION public.team_messages_notify();
