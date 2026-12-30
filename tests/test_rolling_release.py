"""Deployment gates run against fakes, never a production socket."""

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
    assert events == [("test", "blue"), ("switch", "blue"), ("check", "blue")]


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
    assert "/www/" + "a" * 40 in cfg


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
    assert r.runtime_env({"CHAIKA_WEB_DB_POOL_MAX_SIZE": "3"}, "green")[
        "CHAIKA_WEB_DB_POOL_MAX_SIZE"
    ] == "3"


@pytest.mark.parametrize("route,drained", [(False, True), (True, False), (True, True)])
def test_only_stop_the_drained_nonserving_slot(monkeypatch, route, drained):
    calls = []
    row = {
        "Id": "old",
        "State": {"Running": True},
        "Config": {"Labels": {"chaika.slot": "green"}},
    }
    monkeypatch.setattr(r, "inspect", lambda name: row if name == r.PREFIX + "green" else None)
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
    assert r.active() == previous
    assert (tmp_path / "hold").exists()
