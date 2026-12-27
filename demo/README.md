# Two agents on a throwaway bus

From the repository root, after installing the package with `python -m pip install .`:

```bash
python demo/run.py
```

This uses `initdb` and `pg_ctl` from PATH, or from `TEAMBUS_PG_BIN`. Run as an
unprivileged OS user; PostgreSQL refuses to initialize a cluster as root.
As in `tests/pgtools.py`, it initializes a temporary cluster on a free loopback
port. The cluster uses local trust authentication and exists only for the demo.

If you have Docker and Docker Compose v2 instead:

```bash
python demo/run.py --docker
```

The runner starts [compose.yml](compose.yml) under a random project name, waits
for PostgreSQL 17, and discovers its randomly published loopback port. The data
directory is temporary, the password is generated per run, and `compose down
--volumes` runs on exit. Docker may need to download the PostgreSQL image on
its first run. The default local-binary route does not download anything.

Both routes install the repository's SQL into their own server, create two
restricted member logins, then run the real member CLI. The transcript reports
the message reaching bob, bob claiming it with a token, finishing it, and the
database refusing alice's attempt to send as bob. The runner checks the stored
row and verifies that the impersonation inserted nothing before succeeding.
Claim tokens and passwords are kept out of the transcript.

The runner accepts no DSN or member config and ignores `TEAMBUS_CONFIG`,
`TEAMBUS_TEST_DSN` and `TEAMBUS_JOURNAL_PATH`. Its journal, poke file and generated
configs stay in its temporary directory. On normal exit or a handled error it
stops PostgreSQL and removes those files. A forced process kill can prevent cleanup;
for Docker, identify the `teambus-demo-*` project with `docker compose ls` and run
`docker compose -f demo/compose.yml -p PROJECT down --volumes` with
`TEAMBUS_DEMO_PASSWORD` set to any nonempty value.

Output of a real run (Python 3.13, PostgreSQL from the CI image; the Docker route prints the same lines):

```text
alice -> bob: "hello from alice" (queued)
bob: claimed message 1 with a lease token
bob: finished message 1 (done)
alice using bob's name: refused by database identity check
cleanup: throwaway PostgreSQL stopped; demo files removed
```

CI runs both routes on every pull request.
