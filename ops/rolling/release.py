"""Chaika host release gate. Only locally built, pinned Coolify images are eligible."""

import argparse
import errno
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib import error, request

BACK = "yksrm0b8k1hmer5gojcdycpk"
FRONT = "bgw1rrduhberscgcweqdzsyc"
ROOT = Path("/opt/chaika-rolling")
CONF = ROOT / "conf"
WWW = ROOT / "www"
STATE = ROOT / "active.json"
EDGE = "chaika-release-edge"
PREFIX = "chaika-release-"
PORT = {"blue": "18001", "green": "18002"}
REVS = re.compile("[0-9a-f]{40}")
NGINX = "4215feac1aa98db346520e73223eaa713ee1bbd5c64befbaff17291a12c0fa45"
HTTP = request.build_opener(request.ProxyHandler({}))


def check(ok, msg):
    if not ok:
        raise RuntimeError(msg)


def run(*cmd, env=None, timeout=50, must=True):
    p = subprocess.run(cmd, capture_output=True, timeout=timeout, env=env, text=True)
    if p.returncode and must:
        # Never include arguments, raw logs, environment or Docker metadata in errors.
        raise RuntimeError(" ".join(cmd[:2]) + " failed rc=" + str(p.returncode))
    return p.stdout.strip() if not p.returncode else ""


def docker(*args, **kw):
    return run("docker", *args, **kw)


def inspect(name):
    result = docker("container", "inspect", name, must=False)
    return json.loads(result)[0] if result else None


def envs(row):
    return dict(v.split("=", 1) for v in row["Config"]["Env"] if "=" in v)


def source(project):
    names = docker("ps", "--filter", "name=^/" + project + "-", "--format", "{{.Names}}")
    names = [s for s in names.splitlines() if re.fullmatch(project + "-[0-9T]+", s)]
    return inspect(names[0]) if len(names) == 1 else None


def candidate(row, project):
    if not row or not row["State"]["Running"]:
        return None
    if project == BACK and (
        envs(row).get("CHAIKA_RUNTIME_ROLE") != "stage"
        or row["State"].get("Health", {}).get("Status") != "healthy"
    ):
        return None
    image = row["Config"]["Image"]
    if re.fullmatch(project + ":[0-9a-f]{40}", image):
        return image.split(":")[1]
    return None


def stable(probe, *, attempts=25, count=3, pause=1):
    hits = 0
    for _ in range(attempts):
        hits = hits + 1 if probe() else 0
        if hits >= count:
            return True
        time.sleep(pause)
    return False


def runtime_env(src, role):
    # Only application settings, never Docker overrides, paths or loader directives.
    result = {
        k: v
        for k, v in src.items()
        if k.startswith(("CHAIKA_", "SUPPORT_", "IIKO_", "RESTCONTROL_", "TIMEWEB_", "TELEGRAM_"))
        or k in ("TZ", "SOURCE_COMMIT")
    }
    result.pop("CHAIKA_EXTERNAL_COLLECTOR", None)
    if role in PORT:
        result.update(CHAIKA_RUNTIME_ROLE="api", PORT=PORT[role])
    elif role == "worker":
        result.update(CHAIKA_RUNTIME_ROLE="worker", CHAIKA_EXTERNAL_COLLECTOR="1")
    elif role == "collector":
        result.update(CHAIKA_RUNTIME_ROLE="worker")
    else:
        raise ValueError("invalid runtime role")
    if role in PORT or role == "worker":
        # The Dashboard PgBouncer pool has 12 sessions. Leave capacity for direct
        # connections (leader, heartbeat and sync jobs), even during handover.
        cap = 2 if role == "worker" else 4
        key = "CHAIKA_WEB_DB_POOL_MAX_SIZE"
        result["CHAIKA_WEB_DB_POOL_MIN_SIZE"] = "1"
        result[key] = str(min(int(result.get(key, cap)), cap))
    return result


def launch(role, src, image, revision, *, create=False):
    check(REVS.fullmatch(revision), "unpinned image")
    check(re.fullmatch("sha256:[0-9a-f]{64}", image), "image ID required")
    e = runtime_env(envs(src), role)
    check(
        e["CHAIKA_SYNC_ENABLED"].lower() in ("true", "1")
        and e["CHAIKA_IIKO_SHARED_READ_SESSIONS"].lower() in ("true", "1")
        and e.get("CHAIKA_DOCUMENTS_WORKER_ENABLED", "false").lower() in ("false", "0"),
        "unexpected scheduler or documents configuration",
    )
    name = PREFIX + role
    args = ["create" if create else "run"]
    if not create:
        args += ["-d"]
    args += [
        "--name",
        name,
        "--network",
        "container:" + EDGE,
        "--restart",
        "unless-stopped",
        "--stop-timeout",
        "130",
        "--no-healthcheck",
        "--label",
        "chaika.slot=" + role,
        "--label",
        "chaika.version=" + revision,
        "--log-opt",
        "max-size=10m",
        "--log-opt",
        "max-file=3",
    ]
    if role in {"worker", "collector"}:
        # The collector publishes RAW files. Synchronizers open them by snapshot ID.
        args += ["--mount", "type=volume,source=chaika-sync-private,target=/app/.local"]
    # ENV values stay on the host. Docker reads values by name, never from argv or a file.
    for key in e:
        check(re.fullmatch("[A-Za-z_][A-Za-z_0-9]*", key), "invalid setting")
        args += ["--env", key]
    args.append(image)
    if role == "collector":
        args += [
            "python",
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            "8010",
            "--workers",
            "1",
            "--no-access-log",
        ]
    docker(*args, env=os.environ | e)


def gateway(state, static):
    port = PORT[state["slot"]]
    sha = state["front"]
    check(REVS.fullmatch(sha), "invalid frontend revision")
    root = "/www/current-" + state["slot"]
    static = static.replace("root /usr/share/nginx/html;", "listen 18081;\n    root " + root + ";")
    # Never retry automatically, including payments, writes and application POSTs.
    return (
        """worker_processes 2;
error_log /dev/stderr crit;
pid /var/run/nginx.pid;
events { worker_connections 2048; }
http {
    include /etc/nginx/mime.types;
    default_type application/octet-stream;
    map $status $log_failure { default 0; ~^5 1; }
    log_format edge_failure 'chaika_edge ts=$time_iso8601 port=$server_port status=$status '
                            'upstream=$upstream_status seconds=$request_time id=$request_id';
    access_log /dev/stderr edge_failure if=$log_failure;
    sendfile on;
    server_tokens off;
    keepalive_timeout 20s;
    server {
        listen 18080;
        client_max_body_size 64m;
        location ^~ /api/ready { return 404; }
        location / {
            proxy_pass http://127.0.0.1:"""
        + port
        + """;
            proxy_http_version 1.1;
            proxy_set_header Connection "";
            proxy_set_header Host $http_host;
            proxy_set_header X-Forwarded-Proto https;
            proxy_set_header X-Forwarded-For $remote_addr;
            proxy_next_upstream off;
            proxy_connect_timeout 3s;
            proxy_read_timeout 360s;
            proxy_send_timeout 360s;
            proxy_buffering off;
        }
    }
    server {
        listen 127.0.0.1:18083;
        access_log off;
        root """
        + root
        + """;
        return 200 '"""
        + state["slot"]
        + """:$realpath_root';
    }
"""
        + static
        + "\n}\n"
    )


def atomic(path, value):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(value, encoding="utf-8")
    tmp.replace(path)


def save(path, data):
    atomic(path, json.dumps(data, sort_keys=True) + "\n")


def active():
    return json.loads(STATE.read_text())


def config(state):
    static = (ROOT / "frontend.conf").read_bytes()
    check(hashlib.sha256(static).hexdigest() == NGINX, "unexpected nginx template")
    return gateway(state, static.decode())


def probe(port, path, status=200):
    try:
        with HTTP.open(f"http://127.0.0.1:{port}{path}", timeout=5) as res:
            return res.status == status
    except error.HTTPError as ex:
        return ex.code == status
    except OSError:
        return False


def local_get(port, path):
    return docker(
        "exec",
        EDGE,
        "wget",
        "-q",
        "-T",
        "6",
        "-O",
        "-",
        f"http://127.0.0.1:{port}{path}",
        must=False,
        timeout=9,
    )


def healthy(slot):
    return bool(local_get(PORT[slot], "/api/ready"))


def route_is(state):
    # Also accept the old marker during a controller-only migration.
    prefix = state["slot"] + ":"
    return local_get("18083", "/") in (prefix + state["front"], prefix + "/www/" + state["front"])


def on_edge(state):
    return (
        route_is(state)
        and probe(18254, "/api/health")
        and probe(18254, "/api/me", 401)
        and probe(18254, "/api/ready", 404)
        and probe(18255, "/status")
    )


def point_frontend(state):
    # The entire www directory is mounted read-only in the gateway. A relative
    # symlink works in both namespaces. Keep the retiring slot's root intact.
    slot, sha = state["slot"], state["front"]
    check(slot in PORT and REVS.fullmatch(sha), "invalid frontend target")
    target = WWW / sha
    index = target / "index.html"
    check(not target.is_symlink() and index.is_file() and not index.is_symlink(), "invalid build")
    link = WWW / ("current-" + slot)
    if link.is_symlink() and os.readlink(link) == sha:
        return
    check(link.is_symlink() or not link.exists(), "unexpected web root")
    pending = link.with_suffix(".pending")
    if pending.is_symlink():
        pending.unlink()
    pending.symlink_to(sha, target_is_directory=True)
    pending.replace(link)


def switch(state):
    desired = config(state)
    current = CONF / "current.conf"
    slot = state["slot"]
    # A previous signal may not have reached the workers. Confirm both the file
    # and the live, link-aware route before taking the reload-free path.
    if (
        current.is_file()
        and current.read_text(encoding="utf-8") == desired
        and re.fullmatch(slot + r":/www/[0-9a-f]{40}", local_get("18083", "/"))
    ):
        # A reload closes idle keep-alive sockets, including the proxy's pool.
        point_frontend(state)
        return
    atomic(CONF / "check.conf", desired)
    docker("exec", EDGE, "nginx", "-t", "-c", "/routes/check.conf")
    point_frontend(state)
    (CONF / "check.conf").replace(current)
    docker("exec", EDGE, "nginx", "-c", "/routes/current.conf", "-s", "reload")


def promote(old, new):
    check(stable(lambda: healthy(new["slot"])), "readiness failed; active slot unchanged")
    try:
        switch(new)
        check(
            stable(lambda: on_edge(new) and healthy(new["slot"]), attempts=10, count=2),
            "edge verification",
        )
    except Exception as exc:
        switch(old)
        check(stable(lambda: on_edge(old), attempts=10, count=2), "rollback verification failed")
        raise RuntimeError("rollback to previous route") from exc


def frontend(row, sha, previous=""):
    check(candidate(row, FRONT) == sha, "front source changed")
    target = WWW / sha
    if target.exists():
        return
    folder = WWW / (sha + ".incoming")
    check(not folder.exists(), "incomplete previous frontend copy")
    folder.mkdir(mode=0o755)
    try:
        # The reviewed nginx template must match the one used by the source image.
        digest = docker("exec", row["Id"], "sha256sum", "/etc/nginx/conf.d/default.conf")
        check(digest.split()[0] == NGINX, "review new frontend config before activation")
        docker("cp", row["Id"] + ":/usr/share/nginx/html/.", str(folder))
        check(not any(p.is_symlink() for p in folder.rglob("*")), "link in site tree")
        html = (folder / "index.html").read_text()
        assets = re.findall(r'(?:src|href)="/(assets/[\w./-]+)"', html)
        check(
            assets and all(".." not in p and (folder / p).is_file() for p in assets),
            "incomplete frontend assets",
        )
        # Save only this build's manifest. Keep old chunks for already open browser tabs.
        names = [
            p.name
            for p in (folder / "assets").iterdir()
            if p.is_file() and re.fullmatch(r"[\w.-]+", p.name)
        ]
        save(ROOT / (sha + ".assets.json"), names)
        if previous and REVS.fullmatch(previous):
            for name in json.loads((ROOT / (previous + ".assets.json")).read_text()):
                check(re.fullmatch(r"[\w.-]+", name), "invalid asset path")
                dest = folder / "assets" / name
                if not dest.exists():
                    os.link(WWW / previous / "assets" / name, dest)
        folder.rename(target)
    except Exception:
        shutil.rmtree(folder)
        raise


def bootstrap(base, rev, front):
    check(not STATE.exists() and not inspect(EDGE), "edge already present")
    check(REVS.fullmatch(base) and REVS.fullmatch(rev), "unpinned bootstrap")
    row = source(BACK)
    check(row and row["Config"]["Image"] == BACK + ":" + base, "source changed")
    check(not envs(row).get("CHAIKA_RUNTIME_ROLE"), "not original service")
    image = docker("image", "inspect", "-f", "{{.Id}}", "chaika-bootstrap:" + rev)
    CONF.mkdir(exist_ok=True)
    WWW.mkdir(exist_ok=True)
    frontend(source(FRONT), front)
    state = {"slot": "blue", "back": rev, "front": front, "source": "bootstrap"}
    point_frontend(state)
    atomic(CONF / "current.conf", config(state))
    nginx = docker("image", "inspect", "-f", "{{.Id}}", "nginx:alpine")
    docker(
        "run",
        "-d",
        "--name",
        EDGE,
        "--network",
        "coolify",
        "--restart",
        "unless-stopped",
        "-p",
        "127.0.0.1:18254:18080",
        "-p",
        "127.0.0.1:18255:18081",
        "-v",
        str(CONF) + ":/routes:ro",
        "-v",
        str(WWW) + ":/www:ro",
        "--entrypoint",
        "nginx",
        nginx,
        "-c",
        "/routes/current.conf",
        "-g",
        "daemon off;",
    )
    launch("collector", row, image, rev)
    launch("blue", row, image, rev)
    launch("worker", row, image, rev, create=True)
    # Test the actual application UID and volume before taking any production traffic.
    docker(
        "exec",
        PREFIX + "collector",
        "python",
        "-c",
        "from pathlib import Path; Path('/app/.local/.release-check').write_text('v1')",
    )
    docker(
        "run",
        "--rm",
        "--network",
        "none",
        "--volumes-from",
        PREFIX + "worker",
        image,
        "python",
        "-c",
        "from pathlib import Path; p=Path('/app/.local/.release-check'); "
        "assert p.read_text()=='v1'; p.unlink()",
    )
    check(stable(lambda: healthy("blue") and on_edge(state)), "private bootstrap verification")
    save(ROOT / "legacy.json", {"id": row["Id"], "back": base, "front": front})
    save(STATE, state)
    print("Private preview ready. No worker started; no change to ingress.")


def drain_ok(slot):
    # Old nginx processes must finish before the inactive slot can be reused.
    pids = docker("top", EDGE, "-eo", "pid,args")
    if "shutting down" in pids:
        return False
    pid = inspect(EDGE)["State"]["Pid"]
    tcp = Path(f"/proc/{pid}/net/tcp").read_text().splitlines()[1:]
    return not any(
        x.split()[1].endswith(f":{int(PORT[slot]):04X}") and x.split()[3] == "01" for x in tcp
    )


def safe_to_stop(slot, state):
    return (
        slot != state["slot"]
        and route_is(state)
        and stable(lambda: drain_ok(slot), attempts=3, count=3, pause=0.15)
        and healthy(state["slot"])
        and route_is(state)
    )


def retire_idle(state):
    # Keep the container for rollback, release its database sessions only after
    # every old nginx worker has finished. The next timer run retries slow drains.
    slot = "green" if state["slot"] == "blue" else "blue"
    row = inspect(PREFIX + slot)
    if not row or not row["State"]["Running"]:
        return
    check(row["Config"]["Labels"].get("chaika.slot") == slot, "unmanaged container")
    if safe_to_stop(slot, state):
        docker("stop", "-t", "-1", row["Id"], timeout=145)
        print("Drained", slot)


def replace_idle(slot, state, row, sha):
    check(state["slot"] != slot and route_is(state), "unexpected active route")
    check(drain_ok(slot), "draining old requests, retry later")
    name = PREFIX + slot
    idle = inspect(name)
    if idle:
        check(idle["Config"]["Labels"].get("chaika.slot") == slot, "unmanaged container")
        if idle["State"]["Running"]:
            check(safe_to_stop(slot, state), "active not ready or old requests still draining")
            docker("stop", "-t", "-1", idle["Id"], timeout=145)
        docker("rm", idle["Id"])
    launch(slot, row, row["Image"], sha)


def reconcile(force=False):
    old = active()
    row, web = source(BACK), source(FRONT)
    revision, site = candidate(row, BACK), candidate(web, FRONT)
    new = old.copy()
    if revision and (row["Id"] != old["source"] or force):
        slot = "green" if old["slot"] == "blue" else "blue"
        # Candidates must contain this deployment contract before they are even started.
        check(
            docker("exec", row["Id"], "test", "-f", "/app/app/runtime_roles.py", must=True) == "",
            "deployment roles missing",
        )
        replace_idle(slot, old, row, revision)
        new.update(slot=slot, back=revision, source=row["Id"])
    elif force:
        raise RuntimeError("no healthy staging API")
    if site and site != old["front"]:
        frontend(web, site, old["front"])
        new.update(front=site)
    if new == old:
        return
    if new["slot"] != old["slot"]:
        check(stable(lambda: healthy(new["slot"])), "inactive release not ready")
        latest = source(BACK)
        check(
            candidate(latest, BACK) == revision and latest["Id"] == row["Id"], "superseded release"
        )
    if site:
        check(candidate(source(FRONT), FRONT) == site, "frontend changed during activation")
    promote(old, new)
    save(ROOT / "previous.json", old)
    save(STATE, new)
    print("Promoted", new["slot"], new["back"], new["front"])


def rollback():
    old, new = active(), json.loads((ROOT / "previous.json").read_text())
    row = inspect(PREFIX + new["slot"])
    check(
        row and row["Config"]["Labels"].get("chaika.version") == new["back"],
        "previous slot already reused",
    )
    check((WWW / new["front"] / "index.html").is_file(), "previous UI missing")
    (ROOT / "hold").touch()
    check(row["Config"]["Labels"].get("chaika.slot") == new["slot"], "unmanaged container")
    if not row["State"]["Running"]:
        docker("start", row["Id"])
    promote(old, new)
    save(ROOT / "previous.json", old)
    save(STATE, new)
    print("Returned to", new["slot"], "automatic promotion is on hold")


def status():
    state = active()
    print("Serving", state["slot"], state["back"], state["front"])
    for kind in ("blue", "green", "collector", "worker"):
        row = inspect(PREFIX + kind)
        if row:
            print(
                kind,
                row["State"]["Status"],
                row["State"]["StartedAt"],
                row["Config"]["Labels"]["chaika.version"][:9],
                row["RestartCount"],
            )
    print("Edge", on_edge(state), "Ready", healthy(state["slot"]), "Hold", (ROOT / "hold").exists())


def acquire_release_lock(lock, action):
    import fcntl

    # Only periodic reconciliation can be deferred. Never queue a user action
    # (especially rollback) against a possibly different active release.
    deadline = time.monotonic() + 5.0
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK):
                raise
            if action != "sync":
                raise RuntimeError(f"controller busy, {action} was not started") from exc
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                print("Sync deferred, controller lock busy for 5s. Next timer run will recheck.")
                return False
            time.sleep(min(0.25, remaining))
        else:
            return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action", choices=["bootstrap", "sync", "rotate", "rollback", "status", "boot"]
    )
    parser.add_argument("versions", nargs="*")
    args = parser.parse_args()
    with (ROOT / "lock").open("a") as lock:
        if not acquire_release_lock(lock, args.action):
            return
        if args.action == "bootstrap":
            bootstrap(*args.versions)
        elif args.action == "status":
            status()
        elif args.action == "rollback":
            try:
                rollback()
            finally:
                retire_idle(active())
        elif args.action == "boot":
            # Docker startup can race --network container:... after host reboot.
            check((ROOT / "commissioned").exists(), "not commissioned")
            for name in [EDGE, PREFIX + "collector", PREFIX + "worker", PREFIX + active()["slot"]]:
                item = inspect(name)
                check(item and item["State"]["Status"] not in ("paused", "dead"), "not ready")
                if not item["State"]["Running"]:
                    docker("start", name)
        else:
            check((ROOT / "commissioned").exists(), "not commissioned")
            if not (ROOT / "hold").exists():
                try:
                    reconcile(args.action == "rotate")
                finally:
                    retire_idle(active())


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(
            "Release gate stopped:",
            str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__,
            file=sys.stderr,
        )
        sys.exit(1)
