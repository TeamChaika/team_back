"""Real commit graphs and a private staging simulation. No network or Docker access."""

import io
import json
import subprocess
from copy import deepcopy
from types import SimpleNamespace

import pytest

from ops.rolling import release as r


def git(path, *args):
    return subprocess.check_output(
        ["git", "-C", str(path), *args], text=True, stderr=subprocess.PIPE
    ).strip()


@pytest.fixture
def graph(tmp_path):
    repo = tmp_path / "upstream"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "chaikaiiko")
    git(repo, "config", "user.name", "Release Tests")
    git(repo, "config", "user.email", "test@example.invalid")
    git(repo, "config", "commit.gpgsign", "false")
    git(repo, "config", "uploadpack.allowFilter", "true")

    def commit(file, value):
        (repo / file).write_text(value)
        git(repo, "add", file)
        git(repo, "commit", "-qm", value)
        return git(repo, "rev-parse", "HEAD")

    base = commit("app", "before")
    git(repo, "checkout", "-qb", "live")
    live = commit("app", "production fix")
    git(repo, "checkout", "-q", "chaikaiiko")
    fork = commit("feature", "from old release")
    git(repo, "merge", "-q", "--no-ff", "live", "-m", "preserve production via second parent")
    tip = git(repo, "rev-parse", "HEAD")
    return SimpleNamespace(repo=repo, base=base, live=live, fork=fork, tip=tip, commit=commit)


@pytest.fixture
def stage(graph, monkeypatch, tmp_path):
    monkeypatch.setattr(r, "ROOT", tmp_path)
    monkeypatch.setattr(r, "STATE", tmp_path / "active.json")
    monkeypatch.setattr(r, "WWW", tmp_path / "www")
    (tmp_path / "commissioned").touch()
    start = dict(slot="blue", source="original", back=graph.live, front=graph.live)
    r.save(r.STATE, start)
    r.save(tmp_path / "previous.json", start | {"back": graph.base})
    effects = []
    sources = {}
    calls = []

    def deploy(project, revision, ident):
        sources[project] = {
            "Id": ident,
            "Image": "sha256:" + "1" * 64,
            "State": {"Running": True, "Health": {"Status": "healthy"}},
            "Config": {
                "Image": project + ":" + revision,
                "Env": [
                    "CHAIKA_RUNTIME_ROLE=stage",
                    "COOLIFY_BRANCH=chaikaiiko",
                    "SOURCE_COMMIT=" + revision,
                ],
            },
        }

    deploy(r.BACK, graph.tip, "candidate")
    deploy(r.FRONT, graph.tip, "frontend")
    active = {
        "State": {"Running": True},
        "Config": {"Labels": {"chaika.version": graph.live, "chaika.slot": "blue"}},
    }
    monkeypatch.setattr(r, "source", lambda project: deepcopy(sources[project]))
    monkeypatch.setattr(r, "inspect", lambda name: active if name == r.PREFIX + "blue" else None)
    monkeypatch.setattr(r, "route_is", lambda state: True)
    monkeypatch.setattr(r, "docker", lambda *a, **k: "")
    monkeypatch.setattr(r, "stable", lambda probe, **kw: probe())
    monkeypatch.setattr(r, "healthy", lambda slot: True)
    monkeypatch.setattr(r, "on_edge", lambda state: True)
    monkeypatch.setattr(r, "switch", lambda state: effects.append("switch"))
    monkeypatch.setattr(r, "replace_idle", lambda *a: effects.append("replace"))
    monkeypatch.setattr(r, "frontend", lambda *a: effects.append("frontend"))
    monkeypatch.setattr(r, "retire_idle", lambda *a: effects.append("retire"))
    monkeypatch.setattr(r, "repository_url", lambda key: graph.repo.as_uri(), raising=False)

    def workflow(req, timeout):
        calls.append(req.full_url)
        repo = "TeamChaika/team_" + ("back" if "team_back/" in req.full_url else "front")
        run = dict(
            repository={"full_name": repo},
            head_branch="chaikaiiko",
            head_sha=graph.tip,
            event="push",
            status="completed",
            conclusion="success",
            path=".github/workflows/ci.yml",
        )
        run.update(test.override)
        return io.BytesIO(json.dumps({"workflow_runs": [run]}).encode())

    monkeypatch.setattr(r.HTTP, "open", workflow)
    test = SimpleNamespace(
        start=start,
        deploy=deploy,
        sources=sources,
        active=active,
        effects=effects,
        calls=calls,
        override={},
    )
    return test


@pytest.mark.parametrize("project", [r.FRONT, r.BACK])
def test_divergent_branch_blocks_whole_pair_before_touching_standby(stage, graph, project):
    # The ref itself can be rewritten or point to a branch without the production fix.
    git(graph.repo, "update-ref", "refs/heads/chaikaiiko", graph.fork)
    stage.deploy(project, graph.fork, "bad")
    if project == r.FRONT:
        stage.deploy(r.BACK, graph.fork, "api")
        r.save(r.STATE, stage.start | {"back": graph.base})
        stage.active["Config"]["Labels"]["chaika.version"] = graph.base
        (r.WWW / graph.fork).mkdir(parents=True)
    before = r.STATE.read_bytes(), (r.ROOT / "previous.json").read_bytes()
    stage.override["head_sha"] = graph.fork
    side = "front" if project == r.FRONT else "back"
    with pytest.raises(RuntimeError, match=f"{side} .*cannot prove ancestor {graph.live[:12]}"):
        r.reconcile()
    assert stage.effects == []
    assert before == (r.STATE.read_bytes(), (r.ROOT / "previous.json").read_bytes())


def test_second_parent_is_valid_and_checks_both_exact_revisions(stage, graph):
    r.reconcile()
    assert stage.effects == ["replace", "frontend", "switch"]
    assert r.active()["front"] == r.active()["back"] == graph.tip
    assert json.loads((r.ROOT / "previous.json").read_text()) == stage.start
    for side in ("front", "back"):
        assert any(
            "TeamChaika/team_" + side + "/actions/workflows/ci.yml/runs" in u
            and "head_sha=" + graph.tip in u
            and "event=push" in u
            for u in stage.calls
        )


@pytest.mark.parametrize("force,container", [(True, "original"), (False, "rebuilt")])
def test_rotate_and_rebuild_of_old_pin_cannot_bypass_head_check(stage, graph, force, container):
    stage.deploy(r.BACK, graph.live, container)
    stage.deploy(r.FRONT, graph.live, "old")
    with pytest.raises(RuntimeError):
        r.reconcile(force=force)
    assert stage.effects == []


def test_front_only_check_ignores_unchanged_backend_pin(stage, graph):
    stage.deploy(r.BACK, graph.live, "original")
    r.reconcile()
    assert stage.effects == ["frontend", "switch"]
    assert r.active()["back"] == graph.live
    assert stage.calls and all("team_front" in c for c in stage.calls)


def test_api_only_check_ignores_unchanged_frontend_pin(stage, graph):
    stage.deploy(r.FRONT, graph.live, "old")
    r.reconcile()
    assert stage.effects == ["replace", "switch"]
    assert stage.calls and all("team_back" in c for c in stage.calls)


@pytest.mark.parametrize(
    "override",
    [
        {"conclusion": "failure"},
        {"status": "in_progress"},
        {"head_sha": "0" * 40},
        {"event": "pull_request"},
        {"head_branch": "other"},
        {"repository": {"full_name": "another/repo"}},
        {"path": ".github/workflows/something.yml"},
    ],
)
def test_wrong_or_unsuccessful_ci_blocks_before_preparation(stage, override):
    stage.override.update(override)
    with pytest.raises(RuntimeError, match="CI"):
        r.reconcile()
    assert not stage.effects


def test_equal_pair_timer_is_offline(stage, graph, monkeypatch):
    stage.deploy(r.BACK, graph.live, "original")
    stage.deploy(r.FRONT, graph.live, "old")
    monkeypatch.setattr(r, "run", lambda *a, **kw: pytest.fail("unexpected process"))
    r.reconcile()
    assert not stage.calls and not stage.effects


@pytest.mark.parametrize("key", ["COOLIFY_BRANCH", "SOURCE_COMMIT"])
def test_well_formed_image_does_not_override_source_identity(stage, key):
    env = stage.sources[r.FRONT]["Config"]["Env"]
    env[:] = [s for s in env if not s.startswith(key + "=")] + [key + "=wrong"]
    with pytest.raises(RuntimeError):
        r.reconcile()
    assert not stage.effects


def test_timer_refusal_does_not_retire_standby_or_leak_git_errors(stage, monkeypatch):
    pytest.importorskip("fcntl")
    monkeypatch.setattr(
        r, "repository_url", lambda key: (r.ROOT / "private-value").as_uri(), raising=False
    )
    monkeypatch.setattr(r.sys, "argv", ["release.py", "sync"])
    with pytest.raises(RuntimeError) as err:
        r.main()
    assert "private-value" not in str(err.value)
    assert not stage.effects and r.active() == stage.start


def test_missing_ci_does_not_mean_success(stage, monkeypatch):
    monkeypatch.setattr(r.HTTP, "open", lambda *a, **k: io.BytesIO(b'{"workflow_runs":[]}'))
    with pytest.raises(RuntimeError, match="CI"):
        r.reconcile()
    assert not stage.effects


def test_live_slot_disagrees_with_state(stage, graph):
    stage.active["Config"]["Labels"]["chaika.version"] = graph.fork
    with pytest.raises(RuntimeError):
        r.reconcile()
    assert not stage.effects


@pytest.mark.parametrize("change", ["front_container", "branch", "hold", "image"])
def test_final_guard_after_readiness_prevents_stale_switch(stage, graph, change, monkeypatch):
    def ready(slot):
        if change == "front_container":
            stage.sources[r.FRONT]["Id"] = "other"
        if change == "image":
            stage.sources[r.BACK]["Image"] = "sha256:" + "2" * 64
        if change == "branch":
            git(graph.repo, "update-ref", "refs/heads/chaikaiiko", graph.fork)
        if change == "hold":
            (r.ROOT / "hold").touch()
        return True

    monkeypatch.setattr(r, "healthy", ready)
    with pytest.raises(RuntimeError):
        r.reconcile()
    assert "switch" not in stage.effects and r.active() == stage.start


def test_rollback_offline_does_not_lower_next_ancestry_floor(stage, graph, monkeypatch):
    rollback = stage.start | {"back": graph.base, "front": graph.base}
    r.save(r.ROOT / "previous.json", rollback)
    stage.active["Config"]["Labels"]["chaika.version"] = graph.base
    (r.WWW / graph.base).mkdir(parents=True)
    (r.WWW / graph.base / "index.html").touch()
    with monkeypatch.context() as m:
        m.setattr(r, "run", lambda *a, **kw: pytest.fail("rollback must not need Git"))
        r.rollback()
    assert stage.effects == ["switch"] and not stage.calls and (r.ROOT / "hold").exists()
    (r.ROOT / "hold").unlink()
    stage.effects.clear()
    git(graph.repo, "update-ref", "refs/heads/chaikaiiko", graph.fork)
    stage.deploy(r.BACK, graph.fork, "fork")
    stage.deploy(r.FRONT, graph.base, "unchanged")
    stage.override["head_sha"] = graph.fork
    with pytest.raises(RuntimeError, match=f"back .*cannot prove ancestor {graph.live[:12]}"):
        r.reconcile()
    assert not stage.effects


def test_exact_reversion_to_older_tree_is_rejected_even_with_ancestry(stage, graph):
    git(graph.repo, "checkout", "-q", "chaikaiiko")
    git(graph.repo, "rm", "-q", "feature")
    graph.tip = graph.commit("app", "before")
    stage.deploy(r.FRONT, graph.tip, "bad")
    stage.deploy(r.BACK, graph.live, "original")
    with pytest.raises(RuntimeError, match="tree"):
        r.reconcile()
    assert not stage.effects


@pytest.mark.parametrize("side", ["front", "back"])
def test_verify_is_read_only_for_eligible_and_stale_commits(stage, graph, side, monkeypatch):
    pytest.importorskip("fcntl")
    monkeypatch.setattr(r.sys, "argv", ["release.py", "verify", side, graph.tip])
    r.main()
    monkeypatch.setattr(r.sys, "argv", ["release.py", "verify", side, graph.live])
    with pytest.raises(RuntimeError, match="head"):
        r.main()
    assert len(stage.calls) == 1
    assert stage.effects == [] and r.active() == stage.start


def test_rejected_pair_throttles_retries_but_not_new_builds(stage, graph, monkeypatch):
    clock = [1000]
    monkeypatch.setattr(r.time, "time", lambda: clock[0])
    stage.override.update(status="queued")
    with pytest.raises(RuntimeError, match="CI"):
        r.reconcile()
    stage.override.clear()
    clock[0] += 20
    with pytest.raises(RuntimeError, match="deferred"):
        r.reconcile()
    assert len(stage.calls) == 1 and not stage.effects
    stage.deploy(r.FRONT, graph.tip, "new-build")
    stage.override.update(status="queued")
    with pytest.raises(RuntimeError, match="CI"):
        r.reconcile()
    assert len(stage.calls) == 2 and not stage.effects
    clock[0] += 181
    stage.override.clear()
    r.reconcile()
    assert len(stage.calls) == 4 and stage.effects[-1] == "switch"
