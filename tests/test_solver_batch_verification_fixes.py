"""Batch-executor fixes: no pytest on non-Python files, repo-aware acceptance checks."""

import os

import pytest

from refiner import project_solver
from refiner.workflows.solver import verification
from refiner.workflows.solver.reliability import canonical_project_target


def _write(path, text=""):
    os.makedirs(os.path.dirname(str(path)), exist_ok=True)
    with open(str(path), "w", encoding="utf-8") as handle:
        handle.write(text)


@pytest.fixture()
def toolchain(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("cmake", "ctest", "ansible-playbook"):
        tool = bin_dir / name
        tool.write_text("#!/bin/sh\nexit 0\n")
        tool.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))
    return bin_dir


@pytest.fixture()
def cpp_repo(tmp_path):
    root = tmp_path / "nmc"
    _write(root / "nmc_server" / "CMakeLists.txt", "project(nmc_server)\nenable_testing()\n")
    _write(root / "nmc_server" / "src" / "routes.cpp", "int f() { return 1; }\n")
    _write(root / "nmc_server" / "tests" / "routes_test.cpp", "int main() {}\n")
    _write(root / "scripts" / "preflight.py", "print('ok')\n")
    return root


def test_planned_pytest_on_cpp_is_replaced_with_the_cmake_toolchain(cpp_repo, toolchain):
    notes = []
    steps = [
        {"type": "write_file", "path": "nmc_server/tests/routes_test.cpp", "content": "int main() {}\n"},
        {"type": "run_command", "command": "python -m pytest nmc_server/tests/routes_test.cpp", "requirement_ids": ["REQ-001"]},
    ]

    result = verification.retarget_non_python_pytest_steps(steps, project_root=str(cpp_repo), record=notes.append)

    assert result[0] == steps[0]
    commands = [verification.step_command_text(step) for step in result[1:]]
    assert commands[0].startswith("cmake -S ") and commands[1].startswith("cmake --build ")
    assert commands[2].startswith("ctest --test-dir ")
    assert all(step["requirement_ids"] == ["REQ-001"] for step in result[1:])
    assert "Replaced pytest on non-Python files" in notes[0]


def test_local_recovery_never_retries_pytest_on_cpp(cpp_repo, toolchain):
    failure = {
        "command": "python -m pytest nmc_server/tests/routes_test.cpp",
        "workdir": str(cpp_repo),  # _execute_shell_command records the absolute workdir
        "exit_code": 4,
        "stdout": "",
        "stderr": "ERROR: not found: nmc_server/tests/routes_test.cpp",
    }
    log = []

    # The solver passes its output workspace; the toolchain still comes from the project.
    workspace = cpp_repo / "project_solver_output"
    workspace.mkdir()
    steps = project_solver._plan_local_recovery_steps(
        [failure], project_root=str(cpp_repo), venv_path=None, workspace=str(workspace), actions_log=log
    )

    commands = [step["command"] for step in steps]
    assert commands and commands[0].startswith("cmake -S ")
    assert not any(verification.pytest_arguments(command) is not None for command in commands)


def test_local_recovery_drops_options_pytest_rejected(tmp_path):
    _write(tmp_path / "tests" / "test_a.py", "def test_a():\n    pass\n")
    failure = {
        "command": "python -m pytest tests --timeout=300",
        "workdir": ".",
        "exit_code": 4,
        "stdout": "",
        "stderr": "ERROR: usage: pytest [options]\npytest: error: unrecognized arguments: --timeout=300\n",
    }

    recovery = project_solver._plan_local_recovery(command=failure["command"], result=failure, workspace=str(tmp_path), venv_path=None)

    assert recovery["commands"] == [{"command": "python -m pytest tests", "workdir": "."}]
    assert recovery["no_retry"] is True
    steps = project_solver._plan_local_recovery_steps([failure], project_root=str(tmp_path), venv_path=None, workspace=None, actions_log=[])
    assert [step["command"] for step in steps] == ["python -m pytest tests"]


def test_last_failed_rerun_is_not_used_for_usage_errors(tmp_path):
    _write(tmp_path / "pyproject.toml", "[project]\nname = 'x'\n")
    failure = {"command": "python -m pytest", "workdir": ".", "exit_code": 5, "stdout": "no tests ran", "stderr": "error"}

    recovery = project_solver._plan_local_recovery(command="python -m pytest", result=failure, workspace=str(tmp_path), venv_path=None)

    assert not recovery or not any("--lf" in str(command) for command in recovery["commands"])
    failure["exit_code"] = 1
    failure["stdout"] = "1 failed"
    recovery = project_solver._plan_local_recovery(command="python -m pytest", result=failure, workspace=str(tmp_path), venv_path=None)
    assert recovery["commands"] == ["python -m pytest --lf"]


def test_acceptance_checks_follow_the_projects_in_the_repository(cpp_repo, toolchain):
    log = []
    guessed = [
        {"type": "run_command", "command": "python -m pytest", "workdir": "."},
        {"type": "run_command", "command": "cmake -S . -B build", "workdir": "."},
    ]

    steps = verification.repo_aware_acceptance_steps(guessed, str(cpp_repo), actions_log=log)

    commands = [verification.step_command_text(step) for step in steps]
    assert not any(verification.pytest_arguments(command) is not None for command in commands)
    assert not any(command == "cmake -S . -B build" for command in commands)
    assert any(command.startswith("cmake -S " + str(cpp_repo / "nmc_server")) for command in commands)
    assert any(command.startswith("ctest ") for command in commands)


def test_acceptance_checks_add_ansible_syntax_check(tmp_path, toolchain):
    root = tmp_path / "swarmhpc"
    _write(root / "ansible.cfg", "[defaults]\n")
    _write(root / "site.yml", "- hosts: all\n  roles:\n    - common\n")
    _write(root / "roles" / "common" / "tasks" / "main.yml", "- debug: msg=hi\n")

    steps = verification.repo_aware_acceptance_steps([], str(root), actions_log=[])

    assert [step["argv"] for step in steps] == [["ansible-playbook", "--syntax-check", "-i", "localhost,", "site.yml"]]


def test_python_acceptance_checks_are_kept(tmp_path):
    _write(tmp_path / "pytest.ini", "[pytest]\n")
    _write(tmp_path / "tests" / "test_a.py", "def test_a():\n    pass\n")
    guessed = [{"type": "run_command", "command": "python -m pytest", "workdir": "."}]

    assert verification.repo_aware_acceptance_steps(guessed, str(tmp_path), actions_log=[]) == guessed


def test_ctest_counts_as_a_behaviour_test():
    assert project_solver._is_behavior_test_command("ctest --test-dir build --output-on-failure")
    assert not project_solver._is_behavior_test_command("cmake --build build")


@pytest.mark.parametrize(
    "path, canonical",
    [
        ("nmc_server/CMakeLists.txt", True),
        ("cmake/Warnings.cmake", True),
        ("roles/nfs_monitor/tasks/main.yml", True),
        ("playbooks/nfs_monitor.yml", True),
        ("group_vars/all.yml", True),
        ("docker-compose.yml", False),
    ],
)
def test_build_and_ansible_files_stay_in_the_project(tmp_path, path, canonical):
    _, note = canonical_project_target(path, project_root=str(tmp_path), workspace_root=str(tmp_path / "out"))
    assert (note is not None) is canonical


def test_new_playbook_beside_ansible_cfg_is_canonical(tmp_path):
    _write(tmp_path / "ansible.cfg", "[defaults]\n")

    _, note = canonical_project_target("nfs_monitor.yml", project_root=str(tmp_path), workspace_root=str(tmp_path / "out"))

    assert note is not None
