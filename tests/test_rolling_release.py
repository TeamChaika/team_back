"""Deployment gates run against fakes, never a production socket."""

import errno
from types import SimpleNamespace

import pytest

from ops.rolling import release as r


def test_reject_legacy_combined_or_unhealthy_source():
    x = {
        "Config": {"Image": r.BACK + ":" + "f" * 40, "Env": ["CHAIKA_RUNTIME_ROLE=stage"]},
        "State": {"Running": True, "Health": {"Status": "healthy"}},
    }
    assert r.candidate(x, r.BACK) == "f" * 40
    x["Config"]["Env"] = []
    assert r.candidate(x, r.BACK) is None
    x["Config"]["Env"] = ["CHAIKA_RUNTIME_ROLE=stage"]
    x["State"]["Health"]["Status"] = "starting"
    assert r.candidate(x, r.BACK) is None
    x["State"]["Health"]["Status"] = "healthy"
    x["Config"]["Image"] = r.BACK + ":latest"
    assert r.candidate(x, r.BACK) is None


def test_wait_for_consecutive_checks():
    checks = iter([True, False, True, True, True])
    assert not r.stable(lambda: next(checks), count=3, attempts=4, pause=0)
    checks = iter([False, True, True, True])
    assert r.stable(lambda: next(checks), count=3, attempts=4, pause=0)


def test_failed_standby_never_switches_or_removes_active(monkeypatch):
    changes = []
    monkeypatch.setattr(r, "healthy", lambda slot: False)
    monkeypatch.setattr(r, "stable", lambda probe, **kw: probe())
    monkeypatch.setattr(r, "switch", lambda state: changes.append(state))
    with pytest.raises(RuntimeError, match="readiness"):
        r.promote({"slot": "blue"}, {"slot": "green"})
    assert not changes


def test_post_switch_failure_rolls_back(monkeypatch):
    changes = []
    monkeypatch.setattr(r, "healthy", lambda slot: True)
    monkeypatch.setattr(r, "stable", lambda probe, **kw: probe())
    monkeypatch.setattr(r, "switch", lambda state: changes.append(state["slot"]))
    monkeypatch.setattr(r, "on_edge", lambda state: state["slot"] == "blue")
    with pytest.raises(RuntimeError, match="rollback"):
        r.promote({"slot": "blue"}, {"slot": "green"})
    assert changes == ["green", "blue"]


def test_promotion_tests_new_slot_and_keeps_old_for_drain(monkeypatch):
    events = []
    monkeypatch.setattr(r, "healthy", lambda slot: events.append(("test", slot)) or True)
    monkeypatch.setattr(r, "stable", lambda probe, **kw: probe())
    monkeypatch.setattr(r, "switch", lambda state: events.append(("switch", state["slot"])))
    monkeypatch.setattr(r, "on_edge", lambda state: events.append(("check", state["slot"])) or True)
    r.promote({"slot": "green"}, {"slot": "blue"})
    assert events == [("test", "blue"), ("switch", "blue"), ("check", "blue"), ("test", "blue")]


def test_gateway_respects_privacy_and_single_attempt():
    cfg = r.gateway(
        {"slot": "green", "front": "a" * 40}, "server {\nroot /usr/share/nginx/html;\n}"
    )
    assert "127.0.0.1:18002" in cfg and "18001" not in cfg
    assert "proxy_next_upstream off;" in cfg
    assert "location ^~ /api/ready" in cfg
    assert "access_log off;" in cfg
    assert "8010" not in cfg
    assert "listen 18081;" in cfg
    assert "root /www/current-green;" in cfg


def test_runtime_flags_are_not_part_of_the_command_line():
    row = SimpleNamespace()
    row.env = {
        "CHAIKA_RUNTIME_ROLE": "stage",
        "CHAIKA_DB": "hidden",
        "CHAIKA_EXTERNAL_COLLECTOR": "0",
        "PATH": "/tmp",
        "SUPPORT_DATABASE_URL": "hidden",
        "PORT": "8000",
    }
    api = r.runtime_env(row.env, "blue")
    assert api["CHAIKA_RUNTIME_ROLE"] == "api"
    assert api["PORT"] == "18001" and "PATH" not in api
    assert api["CHAIKA_DB"] == api["SUPPORT_DATABASE_URL"] == "hidden"
    worker = r.runtime_env(row.env, "worker")
    assert worker["CHAIKA_RUNTIME_ROLE"] == "worker"
    assert worker["CHAIKA_EXTERNAL_COLLECTOR"] == "1"
    assert "CHAIKA_EXTERNAL_COLLECTOR" not in api


@pytest.mark.parametrize("role", ["worker", "collector", "blue", "green"])
def test_worker_and_collector_share_snapshots_without_copying_secrets(monkeypatch, role):
    calls = []
    src = {
        "Config": {
            "Env": [
                "CHAIKA_SYNC_ENABLED=true",
                "CHAIKA_IIKO_SHARED_READ_SESSIONS=true",
                "CHAIKA_RUNTIME_ROLE=stage",
                "CHAIKA_DATABASE_URL=hidden",
            ]
        }
    }
    monkeypatch.setattr(r, "docker", lambda *args, **kw: calls.append((args, kw)))
    r.launch(role, src, "sha256:" + "0" * 64, "a" * 40)
    args, kw = calls[0]
    assert "hidden" not in repr(args)
    assert kw["env"]["CHAIKA_DATABASE_URL"] == "hidden"
    assert "container:" + r.EDGE in args
    if role in {"worker", "collector"}:
        assert "type=volume,source=chaika-sync-private,target=/app/.local" in args
    else:
        assert not any("chaika-sync-private" in arg for arg in args)


def test_edge_targets_match_private_dashboard_ports(monkeypatch):
    visits = []
    monkeypatch.setattr(r, "route_is", lambda state: True)

    def visit(port, path, status=200):
        visits.append((port, path, status))
        return True

    monkeypatch.setattr(r, "probe", visit)
    assert r.on_edge({"slot": "blue"})
    # Events already uses 18114 and 18115 on this host.
    assert visits == [
        (18254, "/api/health", 200),
        (18254, "/api/me", 401),
        (18254, "/api/ready", 404),
        (18255, "/status", 200),
    ]


@pytest.mark.parametrize("switched", [[], ["chaika-dashboard-ingress"]])
def test_cancelled_handover_preserves_unswitched_connections(monkeypatch, tmp_path, switched):
    import sys

    monkeypatch.setitem(sys.modules, "release", r)
    from ops.rolling import commission as c

    restarts = []
    monkeypatch.setattr(c, "drop", lambda item: tmp_path / item)
    monkeypatch.setattr(r, "stable", lambda check: True)
    monkeypatch.setattr(r, "inspect", lambda name: {"State": {"Running": name == "legacy"}})
    monkeypatch.setattr(
        r, "run", lambda *args: restarts.append(args[2]) if args[1] == "restart" else None
    )
    c.restore({"id": "legacy"}, switched)
    assert restarts == [item + ".service" for item in switched]


def test_drain_includes_pid_for_docker_top_and_preserves_old_nginx_workers(monkeypatch):
    def top(*args):
        assert args == ("top", r.EDGE, "-eo", "pid,args")
        return "PID COMMAND\n12 nginx: worker process is shutting down"

    monkeypatch.setattr(r, "docker", top)
    assert not r.drain_ok("green")


def test_slots_budget_database_connections_for_background_jobs():
    for slot in ("blue", "green", "worker"):
        settings = r.runtime_env({"CHAIKA_WEB_DB_POOL_MAX_SIZE": "8"}, slot)
        assert settings["CHAIKA_WEB_DB_POOL_MIN_SIZE"] == "1"
        assert settings["CHAIKA_WEB_DB_POOL_MAX_SIZE"] == ("2" if slot == "worker" else "4")
    assert (
        r.runtime_env({"CHAIKA_WEB_DB_POOL_MAX_SIZE": "3"}, "green")["CHAIKA_WEB_DB_POOL_MAX_SIZE"]
        == "3"
    )


@pytest.mark.parametrize("route,drained", [(False, True), (True, False), (True, True)])
def test_only_stop_the_drained_nonserving_slot(monkeypatch, route, drained):
    calls = []
    row = {
        "Id": "old",
        "State": {"Running": True},
        "Config": {"Labels": {"chaika.slot": "green"}},
    }
    monkeypatch.setattr(r, "inspect", lambda name: row if name == r.PREFIX + "green" else None)
    monkeypatch.setattr(r, "healthy", lambda slot: True)
    monkeypatch.setattr(r, "route_is", lambda state: route)
    monkeypatch.setattr(r, "drain_ok", lambda slot: slot == "green" and drained)
    monkeypatch.setattr(r, "docker", lambda *args, **kw: calls.append(args))
    r.retire_idle({"slot": "blue"})
    assert calls == ([("stop", "-t", "-1", "old")] if route and drained else [])


def test_rollback_starts_parked_slot_before_readiness(tmp_path, monkeypatch):
    old = {"slot": "green", "back": "b" * 40, "front": "a" * 40}
    previous = old | {"slot": "blue", "back": "c" * 40}
    monkeypatch.setattr(r, "ROOT", tmp_path)
    monkeypatch.setattr(r, "WWW", tmp_path)
    monkeypatch.setattr(r, "STATE", tmp_path / "active.json")
    r.save(r.STATE, old)
    r.save(tmp_path / "previous.json", previous)
    (tmp_path / old["front"]).mkdir()
    (tmp_path / old["front"] / "index.html").touch()
    actions = []
    row = {
        "Id": "standby",
        "State": {"Running": False},
        "Config": {"Labels": {"chaika.version": previous["back"], "chaika.slot": "blue"}},
    }
    monkeypatch.setattr(r, "inspect", lambda name: row)
    monkeypatch.setattr(r, "docker", lambda *args: actions.append(args))
    monkeypatch.setattr(r, "promote", lambda a, b: actions.append(("promote", b["slot"])))
    r.rollback()
    assert actions == [("start", "standby"), ("promote", "blue")]
    assert r.active() == previous | {"accepted": {"back": old["back"], "front": old["front"]}}
    assert (tmp_path / "hold").exists()


def test_ui_switch_keeps_serving_connections_and_accepts_rollback(tmp_path, monkeypatch):
    cfg = tmp_path / "conf"
    cfg.mkdir()
    web = tmp_path / "www"
    web.mkdir()
    old = {"slot": "blue", "front": "a" * 40}
    new = {**old, "front": "b" * 40}
    for state in old, new:
        directory = web / state["front"]
        directory.mkdir()
        (directory / "index.html").write_text(state["front"])
    monkeypatch.setattr(r, "CONF", cfg)
    monkeypatch.setattr(r, "WWW", web)
    monkeypatch.setattr(
        r, "config", lambda state: r.gateway(state, "server { root /usr/share/nginx/html; }")
    )
    calls = []
    monkeypatch.setattr(r, "docker", lambda *args: calls.append(args))
    r.switch(old)
    assert sum("reload" in args for args in calls) == 1
    calls.clear()
    # The file can be ahead of the live workers after an interrupted migration.
    monkeypatch.setattr(r, "local_get", lambda port, path: "blue:" + old["front"])
    r.switch(old)
    assert sum("reload" in args for args in calls) == 1
    calls.clear()
    monkeypatch.setattr(
        r, "local_get", lambda port, path: "blue:/www/" + (web / "current-blue").readlink().name
    )
    r.switch(new)
    assert not calls, "a static build must not disconnect Nginx clients"
    assert (web / "current-blue" / "index.html").read_text() == new["front"]
    r.switch(old)
    assert not calls
    assert (web / "current-blue" / "index.html").read_text() == old["front"]
    with pytest.raises(RuntimeError):
        r.switch({**old, "front": "c" * 40})
    assert (web / "current-blue" / "index.html").read_text() == old["front"]
    r.switch({**new, "slot": "green"})
    assert sum("reload" in args for args in calls) == 1
    assert (web / "current-blue" / "index.html").read_text() == old["front"]


def test_private_readiness_lost_during_switch_restores_old_slot(monkeypatch):
    changes = []
    monkeypatch.setattr(r, "healthy", lambda slot: not changes or slot == "blue")
    monkeypatch.setattr(r, "on_edge", lambda state: True)
    monkeypatch.setattr(r, "stable", lambda probe, **kw: probe())
    monkeypatch.setattr(r, "switch", lambda state: changes.append(state["slot"]))
    with pytest.raises(RuntimeError, match="rollback"):
        r.promote({"slot": "blue"}, {"slot": "green"})
    assert changes == ["green", "blue"]


def test_idle_is_retained_when_active_loses_readiness(monkeypatch):
    calls = []
    row = {"Id": "old", "State": {"Running": True}, "Config": {"Labels": {"chaika.slot": "green"}}}
    monkeypatch.setattr(r, "inspect", lambda name: row)
    monkeypatch.setattr(r, "docker", lambda *args, **kw: calls.append(args))
    monkeypatch.setattr(r, "route_is", lambda state: True)
    monkeypatch.setattr(r, "drain_ok", lambda slot: True)
    monkeypatch.setattr(r, "healthy", lambda slot: False)
    r.retire_idle({"slot": "blue"})
    assert not calls
    with pytest.raises(RuntimeError):
        r.replace_idle("green", {"slot": "blue"}, {}, "d" * 40)
    assert not calls


def test_idle_is_retained_on_late_connection(monkeypatch):
    calls = []
    row = {"Id": "old", "State": {"Running": True}, "Config": {"Labels": {"chaika.slot": "green"}}}
    monkeypatch.setattr(r, "inspect", lambda name: row)
    monkeypatch.setattr(r, "docker", lambda *args, **kw: calls.append(args))
    monkeypatch.setattr(r, "route_is", lambda state: True)
    checks = iter([True, False, False])
    monkeypatch.setattr(r, "drain_ok", lambda slot: next(checks))
    monkeypatch.setattr(r, "healthy", lambda slot: True)
    r.retire_idle({"slot": "blue"})
    assert not calls


def test_gateway_records_only_sanitized_failure_metadata():
    cfg = r.gateway({"slot": "blue", "front": "e" * 40}, "server { root /usr/share/nginx/html; }")
    assert "if=$log_failure" in cfg
    for field in ("$status", "$upstream_status", "$server_port", "$request_id", "$request_time"):
        assert field in cfg
    for private in (
        "$args",
        "$query_string",
        "$uri",
        "$request_body",
        "$request_uri",
        "$http_authorization",
        "$remote_addr",
        "$http_cookie",
    ):
        assert private not in cfg.split("log_format", 1)[1].split(";", 1)[0]
    assert "proxy_next_upstream off;" in cfg


@pytest.fixture
def release_cli(monkeypatch, tmp_path):
    pytest.importorskip("fcntl")
    calls = []
    (tmp_path / "commissioned").touch()
    monkeypatch.setattr(r, "ROOT", tmp_path)
    monkeypatch.setattr(r, "active", lambda: calls.append("active") or {"slot": "blue"})
    monkeypatch.setattr(r, "reconcile", lambda force: calls.append(("sync", force)))
    monkeypatch.setattr(r, "retire_idle", lambda state: calls.append("retire"))
    monkeypatch.setattr(r, "docker", lambda *a, **kw: pytest.fail("unexpected Docker call"))
    monkeypatch.setattr(r.sys, "argv", ["release.py", "sync"])

    # Use a real Linux lock with a deterministic clock for the bounded wait.
    def sleep(seconds):
        assert 0 < seconds <= 0.25
        clock.now += seconds
        assert clock.now <= 5.01, "controller waited indefinitely"

    clock = SimpleNamespace(now=0.0, monotonic=lambda: clock.now, sleep=sleep)
    monkeypatch.setattr(r, "time", clock)
    return calls


def test_sync_waits_out_short_contention_then_runs_once(release_cli, monkeypatch):
    import fcntl

    with (r.ROOT / "lock").open("a") as owner:
        fcntl.flock(owner, fcntl.LOCK_EX)
        advance = r.time.sleep

        def release_after_3s(seconds):
            assert not release_cli
            advance(seconds)
            if r.time.now >= 3:
                fcntl.flock(owner, fcntl.LOCK_UN)

        monkeypatch.setattr(r.time, "sleep", release_after_3s)
        r.main()
    assert r.time.now == 3
    assert release_cli == [("sync", False), "active", "retire"]


def test_busy_timer_defers_without_touching_running_release_then_recovers(release_cli, capsys):
    import fcntl

    with (r.ROOT / "lock").open("a") as owner:
        fcntl.flock(owner, fcntl.LOCK_EX)
        r.main()
        assert r.time.now == 5
        assert release_cli == []
        assert "deferred" in capsys.readouterr().out
        with (r.ROOT / "lock").open("a") as other, pytest.raises(BlockingIOError):
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
    r.main()
    assert release_cli == [("sync", False), "active", "retire"]


def test_sync_checks_hold_after_waiting(release_cli, monkeypatch):
    import fcntl

    with (r.ROOT / "lock").open("a") as owner:
        fcntl.flock(owner, fcntl.LOCK_EX)

        def pause(seconds):
            (r.ROOT / "hold").touch()
            fcntl.flock(owner, fcntl.LOCK_UN)

        monkeypatch.setattr(r.time, "sleep", pause)
        r.main()
    assert (r.ROOT / "hold").exists()
    assert release_cli == []


@pytest.mark.parametrize("action", ["boot", "bootstrap", "rollback", "rotate", "status"])
def test_busy_explicit_action_cannot_claim_success(release_cli, action):
    import fcntl

    r.sys.argv[1] = action
    with (r.ROOT / "lock").open("a") as owner:
        fcntl.flock(owner, fcntl.LOCK_EX)
        with pytest.raises(RuntimeError, match="busy"):
            r.main()
    assert not release_cli and r.time.now == 0


@pytest.mark.parametrize("cause", [errno.EACCES, errno.EIO, errno.EINPROGRESS])
def test_lock_fault_is_not_contention(release_cli, monkeypatch, cause):
    import fcntl

    def broken(*args):
        raise OSError(cause, "fault")

    monkeypatch.setattr(fcntl, "flock", broken)
    with pytest.raises(OSError) as exc:
        r.main()
    assert exc.value.errno == cause
    assert not release_cli and r.time.now == 0


def test_blocking_error_inside_release_is_not_lock_contention(release_cli, monkeypatch):
    def broken(force):
        raise BlockingIOError(errno.EAGAIN, "other resource")

    monkeypatch.setattr(r, "reconcile", broken)
    with pytest.raises(BlockingIOError, match="other resource"):
        r.main()
    assert release_cli == ["active", "retire"]
    assert r.time.now == 0
