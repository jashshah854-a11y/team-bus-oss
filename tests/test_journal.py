"""Execution-journal tests. No database needed: the journal is a local
file and journal commands never touch the store.

Run: python3 -m pytest tests/test_journal.py
     (or plain: python3 tests/test_journal.py)
"""
import importlib.util
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_teambus(journal_path):
    os.environ["TEAMBUS_JOURNAL_PATH"] = journal_path
    spec = importlib.util.spec_from_file_location(
        "teambus_under_test", os.path.join(ROOT, "teambus.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_append_and_read_roundtrip():
    with tempfile.TemporaryDirectory() as d:
        tb = load_teambus(os.path.join(d, "journal.jsonl"))
        assert tb.journal_records() == []
        tb.journal_append({"event": "start", "seq": 1, "member": "alice"})
        tb.journal_append({"event": "heartbeat", "seq": 1, "member": "alice"})
        tb.journal_append({"event": "start", "seq": 2, "member": "bob"})
        recs = tb.journal_records()
        assert [r["event"] for r in recs] == ["start", "heartbeat", "start"]
        assert all("ts" in r and "ts_iso" in r for r in recs)
        only1 = tb.journal_records(seq=1)
        assert len(only1) == 2 and all(r["seq"] == 1 for r in only1)


def test_journal_never_raises_on_bad_path():
    with tempfile.TemporaryDirectory() as d:
        blocker = os.path.join(d, "blocker")
        with open(blocker, "w") as f:
            f.write("not a directory")
        tb = load_teambus(os.path.join(blocker, "journal.jsonl"))
        tb.journal_append({"event": "start", "seq": 1})  # must not raise
        assert tb.journal_records() == []


def test_cmd_journal_outcome_validation():
    with tempfile.TemporaryDirectory() as d:
        tb = load_teambus(os.path.join(d, "journal.jsonl"))
        cfg = {"member": "alice"}
        assert tb.cmd_journal(cfg, "heartbeat", 5) == 0
        assert tb.cmd_journal(cfg, "outcome", 5, "completed", "did it") == 0
        recs = tb.journal_records(seq=5)
        assert [r["event"] for r in recs] == ["heartbeat", "outcome"]
        assert recs[1]["outcome"] == "completed"
        assert recs[1]["source"] == "worker-report"
        try:
            tb.cmd_journal(cfg, "outcome", 5, "maybe")
        except SystemExit:
            pass
        else:
            raise AssertionError("invalid outcome must be refused")


if __name__ == "__main__":
    test_append_and_read_roundtrip()
    test_journal_never_raises_on_bad_path()
    test_cmd_journal_outcome_validation()
    print("test_journal: ok")
