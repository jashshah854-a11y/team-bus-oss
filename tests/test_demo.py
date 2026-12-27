"""The demo's transcript is backed by real restricted PostgreSQL logins."""
from contextlib import redirect_stdout
import io
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "demo"))
import pgtools  # noqa: E402
import run as demo  # noqa: E402


def setUpModule():
    pgtools.start()


def tearDownModule():
    pgtools.stop()


class DemoTests(unittest.TestCase):
    def test_exchange_claim_finish_and_refuse_impersonation(self):
        bus = pgtools.Bus({"alice": "member", "bob": "member"})
        try:
            configs = {member: bus.config(member) for member in ("alice", "bob")}
            configs["forged"] = bus.config("alice", as_member="bob")
            out = io.StringIO()
            with tempfile.TemporaryDirectory() as tmp, redirect_stdout(out):
                demo.exchange(configs, bus.conn, Path(tmp))
            self.assertEqual(out.getvalue().splitlines(), [
                'alice -> bob: "hello from alice" (queued)',
                'bob: claimed message 1 with a lease token',
                'bob: finished message 1 (done)',
                "alice using bob's name: refused by database identity check",
            ])
            self.assertEqual(bus.sql("SELECT from_member, to_member, state FROM team_messages"),
                             [("alice", "bob", "done")])
        finally:
            bus.close()
