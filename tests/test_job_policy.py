"""Unit tests for the job path and trust policy (REFINER-G01)."""

import os

import pytest

from refiner.runtime import job_policy as jp


SECRET = b"test-secret"


def _roots(tmp_path, *, privileged=()):
    owner_root = tmp_path / "projects" / "by-owner" / "alice"
    owner_root.mkdir(parents=True)
    return jp.JobPathRoots(owner_root=str(owner_root), privileged_roots=tuple(str(p) for p in privileged))


# -- trust stamp -----------------------------------------------------------


def test_trust_stamp_round_trips_for_the_same_job_and_owner():
    payload = {}
    jp.stamp_job_trust(payload, job_id="job1", owner="svc_conductor", trust="service", secret=SECRET)
    assert jp.job_trust(payload, job_id="job1", owner="svc_conductor", secret=SECRET) == "service"


@pytest.mark.parametrize(
    "job_id, owner, secret",
    [
        ("job2", "svc_conductor", SECRET),  # stamp copied to another job
        ("job1", "alice", SECRET),  # job transferred or owner edited
        ("job1", "svc_conductor", b"other-secret"),  # forged with another key
    ],
)
def test_trust_stamp_does_not_verify_when_copied_or_edited(job_id, owner, secret):
    payload = {}
    jp.stamp_job_trust(payload, job_id="job1", owner="svc_conductor", trust="service", secret=SECRET)
    assert jp.job_trust(payload, job_id=job_id, owner=owner, secret=secret) == "user"


def test_hand_written_trust_without_signature_is_user():
    payload = {jp.TRUST_PAYLOAD_KEY: "admin"}
    assert jp.job_trust(payload, job_id="job1", owner="alice", secret=SECRET) == "user"
    payload[jp.TRUST_SIGNATURE_KEY] = "0" * 64
    assert jp.job_trust(payload, job_id="job1", owner="alice", secret=SECRET) == "user"


def test_legacy_job_without_stamp_is_user():
    assert jp.job_trust({"workflow": "project_solver"}, job_id="j", owner="o", secret=SECRET) == "user"


def test_client_supplied_reserved_keys_are_stripped():
    payload = {jp.TRUST_PAYLOAD_KEY: "admin", jp.TRUST_SIGNATURE_KEY: "x", "workflow": "project"}
    jp.strip_reserved_payload_keys(payload)
    assert payload == {"workflow": "project"}


# -- owner roots -----------------------------------------------------------


def test_owner_storage_key_is_safe_and_distinguishes_similar_names():
    a = jp.owner_storage_key("alice@example.com")
    b = jp.owner_storage_key("alice-example-com")
    assert a != b
    assert "/" not in a and ".." not in a
    assert jp.owner_storage_key("../../etc").startswith("etc-")


# -- submission ------------------------------------------------------------


@pytest.mark.parametrize("value", ["/etc", "/app/job_data", "~/secrets", "C:/Windows"])
def test_user_absolute_paths_are_refused(tmp_path, value):
    with pytest.raises(jp.JobPolicyError) as err:
        jp.normalize_submitted_job_paths({"project_root": value}, trust="user", roots=_roots(tmp_path))
    assert err.value.field == "project_root"


@pytest.mark.parametrize("value", ["..", "../other", "a/../../b", "./../x"])
def test_user_escaping_relative_paths_are_refused(tmp_path, value):
    with pytest.raises(jp.JobPolicyError):
        jp.normalize_submitted_job_paths({"requirements_path": value}, trust="user", roots=_roots(tmp_path))


def test_user_relative_path_resolves_inside_owner_root(tmp_path):
    roots = _roots(tmp_path)
    payload = jp.normalize_submitted_job_paths({"project_root": "demo/app"}, trust="user", roots=roots)
    assert payload["project_root"] == os.path.realpath(os.path.join(roots.owner_root, "demo/app"))


def test_symlink_inside_owner_root_cannot_escape(tmp_path):
    roots = _roots(tmp_path)
    outside = tmp_path / "victim"
    outside.mkdir()
    os.symlink(str(outside), os.path.join(roots.owner_root, "link"))
    with pytest.raises(jp.JobPolicyError):
        jp.normalize_submitted_job_paths({"project_root": "link"}, trust="user", roots=roots)
    with pytest.raises(jp.JobPolicyError):
        jp.normalize_submitted_job_paths({"project_root": "link/sub"}, trust="user", roots=roots)


def test_user_output_overrides_must_be_relative(tmp_path):
    roots = _roots(tmp_path)
    for name in jp.OUTPUT_PATH_FIELDS:
        with pytest.raises(jp.JobPolicyError):
            jp.normalize_submitted_job_paths({name: "/tmp/x"}, trust="user", roots=roots)
    payload = jp.normalize_submitted_job_paths({"topic_output": "out/doc.md"}, trust="user", roots=roots)
    assert payload["topic_output"] == "out/doc.md"


def test_repo_relative_fields_cannot_escape_the_clone(tmp_path):
    roots = _roots(tmp_path)
    for name in jp.REPO_RELATIVE_FIELDS:
        with pytest.raises(jp.JobPolicyError):
            jp.normalize_submitted_job_paths({name: "../../.."}, trust="service", roots=roots)
        with pytest.raises(jp.JobPolicyError):
            jp.normalize_submitted_job_paths({name: "/abs"}, trust="admin", roots=roots)


def test_context_sources_keep_urls_and_confine_paths(tmp_path):
    roots = _roots(tmp_path)
    payload = jp.normalize_submitted_job_paths(
        {"context_sources": ["https://example.org/a", "notes.md"]}, trust="user", roots=roots
    )
    assert payload["context_sources"][0] == "https://example.org/a"
    assert payload["context_sources"][1].startswith(os.path.realpath(roots.owner_root))
    with pytest.raises(jp.JobPolicyError):
        jp.normalize_submitted_job_paths({"context_sources": ["/etc/passwd"]}, trust="user", roots=roots)


def test_privileged_absolute_paths_must_be_inside_allowed_roots(tmp_path):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    roots = _roots(tmp_path, privileged=(allowed,))
    payload = jp.normalize_submitted_job_paths(
        {"project_root": str(allowed / "repo")}, trust="admin", roots=roots
    )
    assert payload["project_root"] == os.path.realpath(str(allowed / "repo"))
    with pytest.raises(jp.JobPolicyError):
        jp.normalize_submitted_job_paths({"project_root": "/etc"}, trust="service", roots=roots)


def test_delivery_config_default_keyword_is_kept(tmp_path):
    payload = jp.normalize_submitted_job_paths({"delivery_config": "default"}, trust="user", roots=_roots(tmp_path))
    assert payload["delivery_config"] == "default"


# -- runtime roots ---------------------------------------------------------


def _runtime(tmp_path, trust="user", job_id="abcdef0123456789"):
    projects = tmp_path / "projects"
    owner_root = projects / "by-owner" / "alice"
    for path in (owner_root, tmp_path / "jobs" / job_id, tmp_path / "ws" / job_id):
        path.mkdir(parents=True, exist_ok=True)
    return jp.JobRuntimeRoots(
        trust=trust,
        owner_root=str(owner_root),
        job_dir=str(tmp_path / "jobs" / job_id),
        job_workspace=str(tmp_path / "ws" / job_id),
        projects_root=str(projects),
        job_id=job_id,
        privileged_roots=(str(projects), str(tmp_path / "ws")),
    )


def test_runtime_roots_allow_only_the_jobs_own_directories(tmp_path):
    rt = _runtime(tmp_path)
    assert rt.allows(os.path.join(rt.owner_root, "x"))
    assert rt.allows(os.path.join(rt.job_workspace, "repo"))
    assert rt.allows(os.path.join(rt.job_dir, "out.md"))
    assert not rt.allows(str(tmp_path / "ws" / "otherjob" / "repo"))
    assert not rt.allows(str(tmp_path / "projects" / "by-owner" / "bob"))
    assert not rt.allows("/etc/passwd")


def test_runtime_roots_allow_the_jobs_legacy_project_directory_only(tmp_path):
    rt = _runtime(tmp_path)
    assert rt.allows(str(tmp_path / "projects" / "demo-abcdef01"))
    assert not rt.allows(str(tmp_path / "projects" / "demo-12345678"))


def test_privileged_runtime_roots_extend_to_shared_roots(tmp_path):
    rt = _runtime(tmp_path, trust="service")
    assert rt.allows(str(tmp_path / "ws" / "otherjob" / "repo"))
    assert not rt.allows("/etc")


def test_job_output_overrides_resolve_inside_the_job_directory(tmp_path):
    rt = _runtime(tmp_path)
    resolved = jp.resolve_job_output_path("out/report.md", field_name="topic_output", job_dir=rt.job_dir, runtime_roots=rt)
    assert resolved == os.path.realpath(os.path.join(rt.job_dir, "out/report.md"))
    with pytest.raises(jp.JobPolicyError):
        jp.resolve_job_output_path("/etc/cron.d/x", field_name="output_path", job_dir=rt.job_dir, runtime_roots=rt)


# -- extra_args ------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        "--log-file /etc/passwd",
        "--project /",
        "--output=/tmp/x",
        "--log /tmp/x",  # argparse abbreviation of --log-file
        "--config x.json",
        "positional",
        "--llm-timeout",  # missing value
        "--llm-timeout abc",
        "--post-target everywhere",
        "--dry-run=yes",
        "--debug",
    ],
)
def test_user_extra_args_refuse_paths_and_unknown_flags(value):
    with pytest.raises(jp.JobPolicyError):
        jp.validate_user_extra_args(value)


def test_user_extra_args_accept_documented_safe_flags():
    assert jp.validate_user_extra_args("--llm-timeout 120 --post-comments") == "--llm-timeout 120 --post-comments"
    assert jp.validate_user_extra_args("--post-target=jira") == "--post-target jira"


def test_privileged_callers_keep_raw_extra_args(tmp_path):
    payload = jp.normalize_submitted_job_paths(
        {"extra_args": "--templates-dir out"}, trust="admin", roots=_roots(tmp_path)
    )
    assert payload["extra_args"] == "--templates-dir out"
    with pytest.raises(jp.JobPolicyError):
        jp.normalize_submitted_job_paths({"extra_args": "--templates-dir out"}, trust="user", roots=_roots(tmp_path / "u"))
