#!/usr/bin/env python3
"""An isolated two-member exchange; never reads a configured bus or test DSN."""
import argparse
from contextlib import contextmanager, redirect_stdout, closing
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import teambus  # noqa: E402


@contextmanager
def server(directory, docker=False):
    """Like tests/pgtools.py, start a throwaway server and stop it in finally."""
    if docker:
        env = dict(os.environ, TEAMBUS_DEMO_PASSWORD=secrets.token_hex(16))
        empty_env = directory / "empty.env"
        empty_env.touch()
        cmd = ["docker", "compose", "--env-file", str(empty_env), "-f",
               str(Path(__file__).with_name("compose.yml")), "-p",
               "teambus-demo-" + secrets.token_hex(6)]
        try:
            subprocess.run(cmd + ["up", "-d", "--wait", "--wait-timeout", "60"],
                           env=env, check=True, stdout=subprocess.DEVNULL)
            address = subprocess.check_output(cmd + ["port", "postgres", "5432"],
                                              env=env, text=True).strip()
            host, port = address.rsplit(":", 1)
            if host != "127.0.0.1":
                raise RuntimeError("demo PostgreSQL must be bound to loopback")
            yield dict(host=host, port=int(port), user="postgres",
                       password=env["TEAMBUS_DEMO_PASSWORD"], dbname="postgres")
        finally:
            subprocess.run(cmd + ["down", "--volumes"], env=env, check=True,
                           stdout=subprocess.DEVNULL)
        return

    pg_bin = os.environ.get("TEAMBUS_PG_BIN")
    exe = lambda n: str(Path(pg_bin) / (n + (".exe" if os.name == "nt" else ""))) if pg_bin else shutil.which(n)  # noqa: E731
    initdb, pg_ctl = exe("initdb"), exe("pg_ctl")
    if not initdb or not pg_ctl or not Path(initdb).is_file() or not Path(pg_ctl).is_file():
        raise RuntimeError("PostgreSQL not found: set TEAMBUS_PG_BIN to its bin directory, "
                           "put initdb and pg_ctl on PATH, or use --docker")
    data = directory / "data"
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    subprocess.run([initdb, "-D", str(data), "-U", "postgres", "-A", "trust", "-E", "UTF8"],
                   check=True, stdout=subprocess.DEVNULL)
    with (data / "postgresql.conf").open("a", encoding="utf-8") as config:
        config.write("\nlisten_addresses = '127.0.0.1'\nunix_socket_directories = ''\n")
    try:
        subprocess.run([pg_ctl, "-D", str(data), "-o", "-p %d" % port,
                        "-l", str(directory / "postgres.log"), "-w", "start"], check=True,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        yield dict(host="127.0.0.1", port=port, user="postgres", dbname="postgres")
    finally:
        # Also stop a server that started but whose readiness check failed.
        if (data / "postmaster.pid").exists():
            subprocess.run([pg_ctl, "-D", str(data), "-m", "fast", "-w", "stop"],
                           check=True, stdout=subprocess.DEVNULL)


def exchange(configs, conn, directory):
    """Exercise the real CLI and check stored results before reporting success."""
    saved = teambus.POKE_PATH, teambus.JOURNAL_PATH, dict(teambus.OUTPUT)
    teambus.POKE_PATH = str(directory / "poke")
    teambus.JOURNAL_PATH = str(directory / "journal.jsonl")

    def cli(config, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = teambus.main(["--config", str(config)] + list(args))
        if rc != 0:
            raise RuntimeError("demo command failed: %s" % (args,))
        return out.getvalue()

    try:
        cli(configs["alice"], "send", "bob", "hello from alice", "--key", "demo-message")
        inbox = json.loads(cli(configs["bob"], "--json", "inbox"))
        if (inbox["from"], inbox["body"], inbox["state"]) != ("alice", "hello from alice", "queued"):
            raise RuntimeError("unexpected inbox contents")
        print('alice -> bob: "hello from alice" (queued)')
        claim = json.loads(cli(configs["bob"], "--json", "claim"))
        if claim["id"] != inbox["id"] or claim["state"] != "claimed" or not claim["token"]:
            raise RuntimeError("bob did not receive a fenced claim")
        print("bob: claimed message %s with a lease token" % claim["id"])
        cli(configs["bob"], "done", str(claim["id"]), "--token", claim["token"])
        with conn.cursor() as cur:
            cur.execute("SELECT from_member, to_member, body, state FROM team_messages")
            expected = [("alice", "bob", "hello from alice", "done")]
            if cur.fetchall() != expected:
                raise RuntimeError("message was not finished")
        print("bob: finished message %s (done)" % claim["id"])
        try:
            cli(configs["forged"], "send", "alice", "forged message", "--key", "demo-forged")
        except SystemExit as exc:
            if 'is member "alice"' not in str(exc):
                raise
            print("alice using bob's name: refused by database identity check")
        else:
            raise RuntimeError("SECURITY FAILURE: impersonation was accepted")
        with conn.cursor() as cur:
            cur.execute("SELECT from_member, to_member, body, state FROM team_messages")
            if cur.fetchall() != expected:
                raise RuntimeError("impersonation changed the stored messages")
    finally:
        teambus.POKE_PATH, teambus.JOURNAL_PATH, output = saved
        teambus.OUTPUT.clear()
        teambus.OUTPUT.update(output)


def run(docker=False):
    import psycopg2
    with tempfile.TemporaryDirectory(prefix="teambus-demo-") as tmp:
        directory = Path(tmp)
        with server(directory, docker) as admin:
            with closing(psycopg2.connect(**admin)) as conn:
                conn.autocommit = True
                with conn.cursor() as cur:
                    # This server belongs only to this run. No supplied DSN/config is used.
                    cur.execute("CREATE ROLE teambus_agent NOLOGIN")
                    cur.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
                    for filename in ("schema.sql", "api.sql", "grants.sql"):
                        cur.execute((ROOT / filename).read_text(encoding="utf-8"))
                    configs = {}
                    for member in ("alice", "bob"):
                        login = member + "_demo"
                        password = secrets.token_hex(16)
                        cur.execute("CREATE ROLE %s LOGIN PASSWORD %%s IN ROLE teambus_agent" % login,
                                    (password,))
                        cur.execute("INSERT INTO team_members (name, kind, location, db_role) "
                                    "VALUES (%s, 'agent', 'demo', %s)", (member, login))
                        dsn = psycopg2.extensions.make_dsn(**dict(admin, user=login, password=password))
                        cfg = {"member": member, "db": {"transport": "pg-dsn", "dsn": dsn}}
                        path = directory / (member + ".json")
                        path.write_text(json.dumps(cfg), encoding="utf-8")
                        configs[member] = path
                        if member == "alice":
                            cfg["member"] = "bob"
                            forged = directory / "forged.json"
                            forged.write_text(json.dumps(cfg), encoding="utf-8")
                            configs["forged"] = forged
                exchange(configs, conn, directory)
    print("cleanup: throwaway PostgreSQL stopped; demo files removed")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--docker", action="store_true", help="use a disposable Docker Compose server")
    args = parser.parse_args(argv)
    try:
        run(args.docker)
    except (ImportError, OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        print("demo: %s" % exc, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
