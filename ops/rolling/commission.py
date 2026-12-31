"""One-time guarded cutover of the two loopback targets. Does not replace sockets or ACLs."""

import json
from pathlib import Path

import release as r

SERVICES = {"chaika-back-site-ingress": (18110, 18254), "chaika-dashboard-ingress": (18112, 18255)}
WORKER = r.PREFIX + "worker"


def connections(port):
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        for line in Path(table).read_text().splitlines()[1:]:
            fields = line.split()
            if fields[3] == "01" and any(v.endswith(f":{port:04X}") for v in fields[1:3]):
                return True
    return False


def drop(service):
    return Path("/etc/systemd/system") / (service + ".service.d") / "90-chaika-rolling.conf"


def install(changed):
    for service, (original, _) in SERVICES.items():
        cmd = r.run("systemctl", "show", service + ".service", "-p", "ExecStart", "--value")
        r.check(f"systemd-socket-proxyd 127.0.0.1:{original}" in cmd, "unexpected original route")
        r.check(not drop(service).exists(), "already configured")
        r.check(r.run("systemctl", "is-active", service + ".socket") == "active", "inactive socket")
    for service, (_, target) in SERVICES.items():
        file = drop(service)
        file.parent.mkdir(exist_ok=True)
        r.atomic(
            file,
            "[Service]\nExecStart=\nExecStart=/usr/lib/systemd/systemd-socket-proxyd "
            f"127.0.0.1:{target}\n",
        )
    r.run("systemctl", "daemon-reload")
    for service, (original, _) in reversed(list(SERVICES.items())):
        r.check(
            r.stable(
                lambda port=original: not connections(port), attempts=150, count=3, pause=0.08
            ),
            "existing connections did not drain",
        )
        # Only the bridge changes, its listening socket remains open in systemd.
        changed.append(service)
        r.run("systemctl", "restart", service + ".service")
        r.check(r.run("systemctl", "is-active", service + ".socket") == "active", "socket failure")


def restore(legacy, changed):
    if r.inspect(WORKER)["State"]["Running"]:
        r.docker("stop", "-t", "-1", WORKER, timeout=160)
    if not r.inspect(legacy["id"])["State"]["Running"]:
        r.docker("start", legacy["id"])
    r.check(
        r.stable(lambda: r.probe(18110, "/api/health") and r.probe(18110, "/api/me", 401)),
        "legacy rollback not ready",
    )
    for service in SERVICES:
        drop(service).unlink(missing_ok=True)
    r.run("systemctl", "daemon-reload")
    for service in changed:
        r.run("systemctl", "restart", service + ".service")
    print("Original service restored", flush=True)


def pulse():
    # Exactly one scheduler leader, connected from this new worker, and a fresh heartbeat.
    code = """import os,psycopg
with psycopg.connect(os.environ['CHAIKA_DATABASE_URL'],connect_timeout=3) as db:
    db.execute("SET TRANSACTION READ ONLY")
    db.execute("SET LOCAL statement_timeout='3000ms'")
    sql = '''SELECT available AND heartbeat_at>clock_timestamp()-interval '35 seconds',
        (SELECT count(*) FROM pg_locks WHERE locktype='advisory'
         AND (classid::bigint << 32)+objid::bigint=7623011091051 AND granted)
        FROM chaika.scheduler_runtime WHERE singleton'''
    if db.execute(sql).fetchone() != (True,1): raise SystemExit(1)
    print("ok")"""
    return r.docker("exec", WORKER, "python", "-c", code, must=False, timeout=10) == "ok"


def preflight(legacy, state):
    r.check(not (r.ROOT / "commissioned").exists(), "already switched")
    r.check(r.source(r.BACK)["Id"] == legacy["id"], "new API deployment in progress")
    r.check(
        r.candidate(r.source(r.FRONT), r.FRONT) == state["front"], "new site deployment in progress"
    )
    r.check(r.inspect(WORKER)["State"]["Status"] == "created", "worker not staged")
    r.check(
        r.stable(lambda: r.on_edge(state) and r.healthy(state["slot"]), attempts=8),
        "candidate unavailable",
    )
    # Refuse the initial handover during active scheduler or manual work.
    code = """import os,psycopg
with psycopg.connect(os.environ['CHAIKA_DATABASE_URL'],connect_timeout=3) as db:
    db.execute("SET TRANSACTION READ ONLY")
    db.execute("SET LOCAL statement_timeout='3000ms'")
    sql = "SELECT 1 FROM chaika.scheduled_sync_runs WHERE status='running' LIMIT 1"
    if db.execute(sql).fetchone(): raise SystemExit(1)
    sql = "SELECT 1 FROM chaika.manual_sync_requests WHERE state IN ('running','pending') LIMIT 1"
    if db.execute(sql).fetchone(): raise SystemExit(1)
    print("idle")"""
    r.check(
        r.docker("exec", legacy["id"], "python", "-c", code, must=False) == "idle", "active work"
    )


def main():
    import fcntl
    import sys

    legacy = json.loads((r.ROOT / "legacy.json").read_text())
    state = r.active()
    with (r.ROOT / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        preflight(legacy, state)
        print("Readiness passed, no scheduler or manual work", flush=True)
        if sys.argv[1:] != ["--apply"]:
            return
        r.check(all(not drop(x).exists() for x in SERVICES), "unexpected existing drop-in")
        changed = []
        try:
            install(changed)
            print("Gateway online, old ports drained", flush=True)
            r.check(r.stable(lambda: not connections(18110), attempts=20, pause=0.25), "old in use")
            r.check(r.on_edge(state), "edge failed")
            r.docker("stop", "-t", "-1", legacy["id"], timeout=160)
            r.check(not r.inspect(legacy["id"])["State"]["Running"], "legacy still running")
            r.docker("start", WORKER)
            r.check(r.stable(pulse, attempts=35, count=2), "scheduler not ready")
            r.check(r.on_edge(state) and r.healthy(state["slot"]), "postcheck")
            (r.ROOT / "commissioned").touch()
            print("Single scheduler and shared collector ready", flush=True)
        except Exception:
            restore(legacy, changed)
            raise


if __name__ == "__main__":
    main()
