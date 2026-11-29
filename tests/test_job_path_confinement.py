"""Full-app regression tests for REFINER-G01 (job path confinement).

These follow the audit probe ``probe_editor.py``: user "alice" submitted
``{"workflow": "project_solver", "project_root": "<other dir>"}`` and then
read and wrote that directory through the job editor.  Every test here is a
negative test: the attack must be refused.
"""

import json
import os

import flask
import pytest

HAS_REAL_FLASK = hasattr(flask.Flask, "test_client")
if HAS_REAL_FLASK:
    from refiner import refiner_web  # noqa: E402
    from refiner.runtime import job_policy  # noqa: E402

pytestmark = pytest.mark.skipif(not HAS_REAL_FLASK, reason="Flask integration tests require a real Flask runtime")


@pytest.fixture
def app_env(tmp_path, monkeypatch):
    job_root = tmp_path / "job_data"
    projects = job_root / "projects"
    workspaces = job_root / "workspaces"
    for path in (job_root, projects, workspaces):
        path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(refiner_web, "JOB_ROOT", str(job_root))
    monkeypatch.setattr(refiner_web, "PROJECTS_ROOT", str(projects))
    monkeypatch.setattr(refiner_web, "WORKSPACE_ROOT", str(workspaces))
    monkeypatch.setattr(refiner_web, "JOB_EXTRA_ALLOWED_ROOTS", ())
    monkeypatch.setattr(refiner_web.manager, "_run_job", lambda job: None)
    monkeypatch.setattr(refiner_web.manager, "_reserve_tokens", lambda job, estimate: None)
    monkeypatch.setattr(refiner_web.user_store, "has_users", lambda: True)
    monkeypatch.setattr(refiner_web, "_identity_has_service_access", lambda *a, **k: True)
    monkeypatch.setattr(refiner_web, "_chargeable_token_estimate", lambda *a, **k: 0)
    monkeypatch.setattr(refiner_web, "_notify_continuum_autoscaler", lambda: None)
    state = {"user": "g01-alice", "admin": False}
    monkeypatch.setattr(refiner_web, "_current_user", lambda: state["user"])
    monkeypatch.setattr(refiner_web, "_is_admin_user", lambda user: bool(state["admin"]) and user == state["user"])

    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "other_tenant_secret.txt").write_text("TOP-SECRET-PLACEHOLDER\n", encoding="utf-8")
    existing = set(refiner_web.manager.jobs)
    yield {"tmp": tmp_path, "victim": victim, "projects": projects, "job_root": job_root, "state": state}
    # Never leave queued jobs behind: other tests check whether a user is idle.
    with refiner_web.manager.lock:
        for job_id in set(refiner_web.manager.jobs) - existing:
            refiner_web.manager.jobs.pop(job_id, None)


def _submit(client, payload):
    return client.post("/api/jobs", json=payload)


def test_absolute_project_root_from_a_user_is_refused(app_env):
    with refiner_web.app.test_client() as client:
        response = _submit(
            client,
            {"workflow": "project_solver", "project_root": str(app_env["victim"]), "requirements_text": "noop"},
        )
    assert response.status_code == 400
    body = response.get_json()
    assert body["error"] == "job_policy_violation"
    assert body["field"] == "project_root"
    assert not (app_env["victim"] / "planted.txt").exists()


@pytest.mark.parametrize(
    "payload",
    [
        {"workflow": "project_solver", "project_root": "../../../victim"},
        {"workflow": "project_solver", "project_name": "x", "requirements_path": "/etc/passwd"},
        {"workflow": "project_solver", "project_name": "x", "requirements_text": "r", "output_path": "/tmp/overwrite"},
        {"workflow": "topic_research", "topic_source": "t", "topic_output": "/etc/cron.d/job"},
        {"workflow": "topic_research", "topic_source": "t", "references_output": "../../x"},
        {"workflow": "delivery_pipeline", "delivery_project_root": "/app"},
        {"workflow": "project_solver", "project_name": "x", "requirements_text": "r", "extra_args": "--log-file /etc/x"},
        {"workflow": "project_solver", "repo_url": "o/r", "repo_subdir": "../../.."},
        {"workflow": "topic_research", "topic_source": "t", "context_sources": ["/var/run/secrets/kubernetes.io/serviceaccount/token"]},
    ],
)
def test_user_payload_paths_outside_the_workspace_are_refused(app_env, payload):
    with refiner_web.app.test_client() as client:
        response = _submit(client, payload)
    assert response.status_code == 400, response.get_json()
    assert response.get_json()["error"] == "job_policy_violation"


def test_estimate_endpoint_does_not_walk_arbitrary_directories(app_env):
    with refiner_web.app.test_client() as client:
        response = client.post(
            "/api/jobs/estimate",
            json={"workflow": "project_solver", "project_root": str(app_env["victim"])},
        )
    assert response.status_code == 400
    assert response.get_json()["field"] == "project_root"


def test_symlinked_workspace_entry_is_refused(app_env):
    owner_root = refiner_web._owner_workspace_root("g01-alice")
    os.makedirs(owner_root, exist_ok=True)
    os.symlink(str(app_env["victim"]), os.path.join(owner_root, "escape"))
    with refiner_web.app.test_client() as client:
        response = _submit(client, {"workflow": "project_solver", "project_root": "escape"})
    assert response.status_code == 400


def test_relative_project_root_is_confined_and_editable(app_env):
    owner_root = refiner_web._owner_workspace_root("g01-alice")
    project = os.path.join(owner_root, "mine")
    os.makedirs(project)
    with open(os.path.join(project, "README.md"), "w", encoding="utf-8") as handle:
        handle.write("hello\n")
    with refiner_web.app.test_client() as client:
        response = _submit(client, {"workflow": "project_solver", "project_root": "mine", "requirements_text": "r"})
        assert response.status_code == 200, response.get_json()
        job_id = response.get_json()["id"]
        job = refiner_web.manager.get_job(job_id)
        assert job.payload["project_root"] == os.path.realpath(project)
        assert refiner_web._job_trust(job) == "user"
        roots = client.get(f"/api/jobs/{job_id}/editor/roots").get_json()["roots"]
        assert [entry["id"] for entry in roots] == ["project"]
        read = client.get(f"/api/jobs/{job_id}/editor/file", query_string={"root": "project", "path": "README.md"})
        assert read.status_code == 200
        assert read.get_json()["content"] == "hello\n"


def test_client_cannot_forge_a_privileged_trust_stamp(app_env):
    with refiner_web.app.test_client() as client:
        response = _submit(
            client,
            {
                "workflow": "project_solver",
                "project_name": "p",
                "requirements_text": "r",
                job_policy.TRUST_PAYLOAD_KEY: "admin",
                job_policy.TRUST_SIGNATURE_KEY: "f" * 64,
            },
        )
    assert response.status_code == 200
    job = refiner_web.manager.get_job(response.get_json()["id"])
    assert refiner_web._job_trust(job) == "user"


def test_admin_absolute_path_must_still_be_inside_an_allowed_root(app_env, monkeypatch):
    app_env["state"]["user"] = "root-admin"
    app_env["state"]["admin"] = True
    with refiner_web.app.test_client() as client:
        refused = _submit(client, {"workflow": "project_solver", "project_root": str(app_env["victim"])})
        assert refused.status_code == 400
        monkeypatch.setattr(refiner_web, "JOB_EXTRA_ALLOWED_ROOTS", (str(app_env["victim"]),))
        accepted = _submit(
            client,
            {"workflow": "project_solver", "project_root": str(app_env["victim"]), "requirements_text": "r"},
        )
    assert accepted.status_code == 200, accepted.get_json()
    job = refiner_web.manager.get_job(accepted.get_json()["id"])
    assert refiner_web._job_trust(job) == "admin"


def test_editor_drops_a_legacy_payload_path_outside_the_job_roots(app_env):
    """A job persisted before the policy (or edited on disk) is not exposed."""
    job = refiner_web.Job(
        job_id="legacyjob0000000000000000000000",
        payload={"workflow": "project_solver", "project_root": str(app_env["victim"])},
        owner="g01-alice",
    )
    refiner_web.manager.jobs[job.job_id] = job
    try:
        with refiner_web.app.test_client() as client:
            roots = client.get(f"/api/jobs/{job.job_id}/editor/roots").get_json()["roots"]
            read = client.get(
                f"/api/jobs/{job.job_id}/editor/file",
                query_string={"root": "project", "path": "other_tenant_secret.txt"},
            )
            write = client.put(
                f"/api/jobs/{job.job_id}/editor/file",
                json={"root": "project", "path": "planted.txt", "content": "written by alice"},
            )
        assert roots == []
        assert read.status_code == 400
        assert write.status_code == 400
        assert not (app_env["victim"] / "planted.txt").exists()
    finally:
        refiner_web.manager.jobs.pop(job.job_id, None)


def test_worker_refuses_to_run_a_legacy_job_with_an_outside_path(app_env):
    job = refiner_web.Job(
        job_id="legacyjob1111111111111111111111",
        payload={"workflow": "project_solver", "project_root": str(app_env["victim"])},
        owner="g01-alice",
    )
    with pytest.raises(ValueError, match="Job path refused"):
        refiner_web.manager._enforce_job_path_policy(job)
    with pytest.raises(ValueError, match="Job path refused"):
        refiner_web.manager._resolve_project_root(job)


def test_research_editor_cannot_rewrite_job_metadata(app_env):
    app_env["state"]["user"] = "g01-alice"
    with refiner_web.app.test_client() as client:
        response = _submit(client, {"workflow": "topic_research", "topic_source": "a topic"})
        assert response.status_code == 200
        job_id = response.get_json()["id"]
        meta = os.path.join(str(app_env["job_root"]), job_id, refiner_web.JOB_META_FILENAME)
        before = open(meta, encoding="utf-8").read()
        write = client.put(
            f"/api/jobs/{job_id}/editor/file",
            json={"root": "job", "path": refiner_web.JOB_META_FILENAME, "content": json.dumps({"owner": "x"})},
        )
        delete = client.post(
            f"/api/jobs/{job_id}/editor/ops",
            json={"root": "job", "action": "delete", "path": "events.jsonl"},
        )
        allowed = client.put(
            f"/api/jobs/{job_id}/editor/file",
            json={"root": "job", "path": "notes.md", "content": "ok"},
        )
    assert write.status_code == 400
    assert write.get_json()["error"] == "protected_path"
    assert delete.status_code == 400
    assert allowed.status_code == 200
    assert open(meta, encoding="utf-8").read() == before
