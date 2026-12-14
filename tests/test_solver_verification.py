"""Repository-aware verification shared by the batch and agent executors."""

import os

import pytest

from refiner.workflows.solver import verification as v
from refiner.workflows.solver.command_policy import evaluate_command_policy


def _write(path, text=""):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    return path


@pytest.fixture()
def tools(tmp_path):
    """A PATH holding stand-ins for the toolchains (never executed by these tests)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("cargo", "cmake", "ctest", "npm", "ansible-playbook", "ansible-lint", "python"):
        tool = bin_dir / name
        tool.write_text("#!/bin/sh\nexit 0\n")
        tool.chmod(0o755)
    return {"PATH": str(bin_dir), "TMPDIR": str(tmp_path / "tmp")}


def _labels(plan):
    return [command.display for command in plan.commands]


def test_cargo_project_runs_check_then_test(tmp_path, tools):
    repo = tmp_path / "repo"
    _write(str(repo / "Cargo.toml"), '[package]\nname = "x"\nversion = "0.1.0"\n')
    _write(str(repo / "src" / "lib.rs"), "pub fn f() {}\n")

    plan = v.plan_verification(str(repo), ["src/lib.rs"], env=tools)

    assert [c.argv[:2] for c in plan.commands] == [("cargo", "check"), ("cargo", "test")]
    test = plan.commands[1]
    assert test.behavior and test.requires == plan.commands[0].label
    assert dict(test.env)["CARGO_TARGET_DIR"].startswith(tools["TMPDIR"])


def test_cmake_project_in_subdirectory_configures_builds_and_runs_ctest(tmp_path, tools):
    repo = tmp_path / "nmc"
    _write(
        str(repo / "nmc_server" / "CMakeLists.txt"),
        "cmake_minimum_required(VERSION 3.16)\nproject(nmc_server)\nenable_testing()\nadd_test(NAME t COMMAND t)\n",
    )
    _write(str(repo / "nmc_server" / "src" / "routes.cpp"), "int f() { return 1; }\n")

    plan = v.plan_verification(str(repo), ["nmc_server/src/routes.cpp"], env=tools)

    argvs = [c.argv for c in plan.commands]
    assert argvs[0][:2] == ("cmake", "-S") and argvs[0][2] == str(repo / "nmc_server")
    assert argvs[1][:2] == ("cmake", "--build")
    assert argvs[2][0] == "ctest" and "--output-on-failure" in argvs[2]
    # The build directory is scratch space, never inside the repository.
    assert not argvs[0][4].startswith(str(repo))
    assert plan.commands[2].behavior


def test_cpp_file_outside_every_cmake_project_fails_as_orphan(tmp_path, tools):
    repo = tmp_path / "nmc"
    _write(str(repo / "nmc_client" / "CMakeLists.txt"), "project(nmc_client)\n")
    _write(str(repo / "tests" / "client_test.cpp"), "int main() {}\n")

    plan = v.plan_verification(str(repo), ["tests/client_test.cpp"], env=tools)
    report = v.run_verification(plan, lambda *_: v.ExecutionOutcome(executed=True, success=True, exit_code=0))

    assert plan.commands[0].inprocess == "orphan"
    assert not report.passed
    assert "not part of any CMake project" in report.summary()
    # The real project is still built.
    assert any(c.argv[:1] == ("cmake",) for c in plan.commands)


def test_ansible_role_change_syntax_checks_the_playbooks_using_it(tmp_path, tools, monkeypatch):
    repo = tmp_path / "swarmhpc"
    _write(str(repo / "ansible.cfg"), "[defaults]\nroles_path = roles\n")
    _write(str(repo / "roles" / "nfs_monitor" / "tasks" / "main.yml"), "- name: probe\n  debug: msg=hi\n")
    _write(str(repo / "playbooks" / "nfs.yml"), "- hosts: all\n  roles:\n    - nfs_monitor\n")
    _write(str(repo / "playbooks" / "other.yml"), "- hosts: all\n  roles:\n    - other\n")

    plan = v.plan_verification(str(repo), ["roles/nfs_monitor/tasks/main.yml"], env=tools)

    syntax = [c for c in plan.commands if c.argv[:1] == ("ansible-playbook",)]
    assert [c.argv for c in syntax] == [("ansible-playbook", "--syntax-check", "-i", "localhost,", "playbooks/nfs.yml")]
    lint = [c for c in plan.commands if c.argv[:1] == ("ansible-lint",)]
    assert lint and lint[0].advisory and "--offline" in lint[0].argv
    # Every planned command is allowed by the strict command policy.
    monkeypatch.setenv("REFINER_SOLVER_COMMAND_POLICY_MODE", "strict")
    for command in syntax + lint:
        assert evaluate_command_policy(list(command.argv)).allowed


def test_ansible_without_ansible_playbook_falls_back_to_yaml_parse(tmp_path):
    repo = tmp_path / "swarmhpc"
    _write(str(repo / "ansible.cfg"), "[defaults]\n")
    bad = _write(str(repo / "site.yml"), "- hosts: all\n  tasks:\n    - debug: [unclosed\n")

    plan = v.plan_verification(str(repo), [bad], env={"PATH": str(tmp_path / "empty")})
    report = v.run_verification(plan, lambda *_: pytest.fail("no command may run"))

    assert plan.commands[-1].inprocess == "yaml_parse"
    assert not report.passed and "site.yml" in report.summary()


def test_python_project_with_pytest_config_runs_pytest(tmp_path, tools):
    repo = tmp_path / "py"
    _write(str(repo / "pytest.ini"), "[pytest]\n")
    _write(str(repo / "pkg" / "mod.py"), "X = 1\n")

    plan = v.plan_verification(str(repo), ["pkg/mod.py"], env=tools)

    assert plan.commands[0].argv[:3] == ("python", "-m", "pytest")
    assert plan.commands[0].behavior


def test_node_project_runs_npm_test_unless_placeholder(tmp_path, tools):
    repo = tmp_path / "web"
    _write(str(repo / "package.json"), '{"scripts": {"test": "jest"}}')
    _write(str(repo / "src" / "a.js"), "module.exports = 1;\n")
    plan = v.plan_verification(str(repo), ["src/a.js"], env=tools)
    assert ("npm", "test") in [c.argv for c in plan.commands]

    _write(str(repo / "package.json"), '{"scripts": {"test": "echo \\"Error: no test specified\\" && exit 1"}}')
    plan = v.plan_verification(str(repo), ["src/a.js"], env=tools)
    assert ("npm", "test") not in [c.argv for c in plan.commands]


def test_docs_only_change_is_not_applicable_with_a_reason(tmp_path, tools):
    repo = tmp_path / "docs"
    _write(str(repo / "README.md"), "# x\n")

    plan = v.plan_verification(str(repo), ["README.md"], env=tools)

    assert not plan.applicable
    assert "README.md" in plan.not_applicable_reason


def test_missing_toolchain_is_reported_as_skipped(tmp_path):
    repo = tmp_path / "repo"
    _write(str(repo / "Cargo.toml"), "[package]\nname='x'\n")
    _write(str(repo / "src" / "main.rs"), "fn main() {}\n")

    plan = v.plan_verification(str(repo), ["src/main.rs"], env={"PATH": str(tmp_path / "nothing")})

    assert not plan.applicable
    assert "cargo is not installed" in plan.not_applicable_reason


def test_run_verification_skips_dependents_of_a_failed_step(tmp_path, tools):
    repo = tmp_path / "nmc"
    _write(str(repo / "CMakeLists.txt"), "project(x)\nenable_testing()\n")
    _write(str(repo / "main.cpp"), "int main() {}\n")
    plan = v.plan_verification(str(repo), ["main.cpp"], env=tools)
    calls = []

    def execute(argv, workdir, timeout, env):
        calls.append(argv)
        return v.ExecutionOutcome(executed=True, success=False, exit_code=1, stderr="CMake Error: boom")

    report = v.run_verification(plan, execute)

    assert len(calls) == 1  # configure failed; build and ctest never ran
    assert not report.passed
    assert "CMake Error: boom" in report.summary()


def test_blocked_command_fails_verification(tmp_path, tools):
    repo = tmp_path / "py"
    _write(str(repo / "pytest.ini"), "[pytest]\n")
    plan = v.plan_verification(str(repo), env=tools)

    report = v.run_verification(
        plan,
        lambda *_: v.ExecutionOutcome(executed=False, success=False, blocked_reason="general commands are disabled"),
    )

    assert not report.passed
    assert "blocked by policy" in report.summary()


def test_retarget_pytest_on_cpp_uses_the_cmake_toolchain(tmp_path, tools):
    repo = tmp_path / "nmc"
    _write(str(repo / "CMakeLists.txt"), "project(nmc)\n")
    _write(str(repo / "tests" / "routes_test.cpp"), "int main() {}\n")

    assert v.pytest_targets_non_python("python -m pytest tests/routes_test.cpp -q") == ["tests/routes_test.cpp"]
    assert v.pytest_targets_non_python("python -m pytest tests/test_x.py") == []
    assert v.retarget_non_python_pytest("python -m pytest tests", project_root=str(repo)) is None

    plan = v.retarget_non_python_pytest(
        "python -m pytest tests/routes_test.cpp --timeout=300", project_root=str(repo), env=tools
    )
    assert plan is not None and plan.commands[0].argv[0] == "cmake"


def test_pytest_usage_errors_and_rejected_options():
    assert v.pytest_usage_error(4, "")
    assert v.pytest_usage_error(None, "pytest: error: unrecognized arguments: --timeout=300")
    assert not v.pytest_usage_error(1, "1 failed")
    output = "ERROR: usage: pytest [options]\npytest: error: unrecognized arguments: --timeout=300\n"
    assert v.strip_unrecognized_pytest_args("python -m pytest tests --timeout=300 -q", output) == "python -m pytest tests -q"
    assert v.strip_unrecognized_pytest_args("python -m pytest tests -q", "1 failed") is None


def test_head_tail_keeps_both_ends():
    text = "HEAD" + "x" * 10_000 + "TAIL"
    clipped = v.head_tail(text, 500)
    assert clipped.startswith("HEAD") and clipped.endswith("TAIL") and len(clipped) <= 520


@pytest.mark.parametrize(
    "command, allowed",
    [
        ("npm test", True),
        ("ctest --test-dir build --output-on-failure", True),
        ("ansible-playbook --syntax-check -i localhost, site.yml", True),
        ("ansible-playbook --syntax-check --inventory=localhost, site.yml", True),
        ("ansible-playbook site.yml", False),
        ("ansible-playbook --syntax-check -i inventory/hosts.py site.yml", False),
        ("ansible-playbook --syntax-check --inventory=hosts.ini site.yml", False),
        ("ansible-playbook --syntax-check --vault-password-file pass.sh site.yml", False),
        ("ansible-playbook --syntax-check -e x=1 site.yml", False),
        ("ansible-lint --offline --nocolor site.yml", True),
        ("ansible-lint --offline --fix site.yml", False),
        ("ansible-lint site.yml", False),
    ],
)
def test_strict_policy_allows_only_read_only_verification_forms(monkeypatch, command, allowed):
    monkeypatch.setenv("REFINER_SOLVER_COMMAND_POLICY_MODE", "strict")
    decision = evaluate_command_policy(command)
    assert decision.allowed is allowed, decision.reason
    if allowed:
        assert decision.category == "verification"
