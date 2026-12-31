import pytest

from refiner import project_solver


def test_counter_requirements_get_safe_local_plan(tmp_path):
    source = project_solver.RequirementSource(
        path="requirements.md",
        requirements_text=(
            "Create index.html with increment and reset buttons. "
            "Add styles.css and app.js."
        ),
        requirement_lines=[],
        todo_lines=[],
        context_excerpt="",
    )
    intent = project_solver._classify_local_intent(source, str(tmp_path))
    plan = project_solver._build_local_plan_from_intent(
        intent,
        source,
        str(tmp_path),
        {"languages": ["javascript"], "build_systems": []},
        allow_run=True,
        required_ids={"REQ-001"},
    )

    assert intent["intent"] == "static_counter_app"
    assert plan is not None
    assert plan["done"] is True
    paths = {step["path"] for step in plan["plan"] if "path" in step}
    assert {"index.html", "styles.css", "app.js", "smoke_test.js"} <= paths
    commands = [step.get("command", "") for step in plan["plan"]]
    assert any("node --check app.js" in command for command in commands)
    assert any("http.server" in command for command in commands)

    files = {step["path"]: step["content"] for step in plan["plan"] if step.get("type") == "write_file"}
    assert all(label in files["index.html"] for label in ("Increment", "Decrement", "Reset"))
    assert "value -= 1" in files["app.js"]
    assert "handlers.decrement" in files["smoke_test.js"]


def test_smoke_test_is_a_valid_runnable_example_for_a_module(tmp_path):
    module = tmp_path / "app.js"
    smoke_test = tmp_path / "smoke_test.js"
    module.write_text("// REQ-001\nconsole.log('counter');\n", encoding="utf-8")
    smoke_test.write_text("// REQ-001\nconsole.log('example');\n", encoding="utf-8")

    registry = project_solver._build_module_registry(
        {
            "requirements": [
                {"id": "REQ-001", "title": "Counter", "description": "Counter app"},
            ]
        },
        {
            "requirements.md": [
                {
                    "is_code": True,
                    "abs_path": str(module),
                    "path": "app.js",
                    "summary": "Counter module",
                    "requirement_ids": ["REQ-001"],
                },
                {
                    "is_code": True,
                    "abs_path": str(smoke_test),
                    "path": "smoke_test.js",
                    "summary": "Runnable counter smoke test",
                    "requirement_ids": ["REQ-001"],
                },
            ]
        },
        str(tmp_path),
    )

    app_entry = next(item for item in registry["modules"] if item["path"] == "app.js")
    assert app_entry["tests"] == ["smoke_test.js"]
    assert app_entry["examples"] == ["smoke_test.js"]
    assert registry["missing_examples"] == []


COUNTER_FILES = ("index.html", "styles.css", "app.js", "smoke_test.js", "README.md")
CONTRACT_FILES = ("validation_report.md", "test_contract.py")
COUNTER_REQUEST = "Create a counter in index.html, styles.css and app.js with increment and reset buttons."
CONTRACT_REQUEST = (
    "Validate the contract in the isolated starter workspace. "
    "Create validation_report.md and test_contract.py, then run python -m pytest -q."
)


def _local_plan(project_root, requirements_text):
    source = project_solver.RequirementSource(
        path="requirements.md",
        requirements_text=requirements_text,
        requirement_lines=[],
        todo_lines=[],
        context_excerpt="",
    )
    return project_solver._build_local_plan_from_intent(
        project_solver._classify_local_intent(source, str(project_root)),
        source,
        str(project_root),
        {"languages": [], "build_systems": []},
        allow_run=False,
        required_ids=set(),
    )


def _planned_files(plan):
    return {step["path"] for step in (plan or {}).get("plan", []) if step.get("type") == "write_file"}


def _apply(plan, project_root):
    actions = []
    for step in plan["plan"]:
        project_solver._apply_step(str(project_root), step, allow_run=False, actions_log=actions)
    return actions


def test_a_styling_request_never_replaces_the_projects_own_files(tmp_path):
    for name in COUNTER_FILES:
        (tmp_path / name).write_text(f"the project's own {name}\n", encoding="utf-8")

    plan = _local_plan(tmp_path, "Use a dark header in index.html, styles.css and app.js")
    if plan:
        _apply(plan, tmp_path)

    assert {name: (tmp_path / name).read_text(encoding="utf-8") for name in COUNTER_FILES} == {
        name: f"the project's own {name}\n" for name in COUNTER_FILES
    }
    assert not _planned_files(plan)


@pytest.mark.parametrize(
    "request_text",
    [
        "Use a dark header in index.html, styles.css and app.js",
        "Reset the styles in index.html, styles.css and app.js after an encounter",
        "Write a Python function that increments a number",
        "Write a Python counter class with increment and reset methods",
    ],
)
def test_the_counter_plan_needs_a_request_for_a_counter(tmp_path, request_text):
    assert not _planned_files(_local_plan(tmp_path, request_text))


@pytest.mark.parametrize(
    ("request_text", "existing"),
    [(COUNTER_REQUEST, name) for name in COUNTER_FILES] + [(CONTRACT_REQUEST, name) for name in CONTRACT_FILES],
)
def test_a_built_in_plan_is_not_offered_when_one_of_its_files_exists(tmp_path, request_text, existing):
    assert existing in _planned_files(_local_plan(tmp_path, request_text))

    (tmp_path / existing).write_text("own content\n", encoding="utf-8")

    assert not _planned_files(_local_plan(tmp_path, request_text))


@pytest.mark.parametrize("existing", ["public/index.html", "web/App.js", "docs/readme.md"])
def test_a_file_of_the_same_name_in_a_subdirectory_counts(tmp_path, existing):
    path = tmp_path / existing
    path.parent.mkdir()
    path.write_text("own content\n", encoding="utf-8")

    assert not _planned_files(_local_plan(tmp_path, COUNTER_REQUEST))


@pytest.mark.parametrize(
    ("request_text", "names"), [(COUNTER_REQUEST, COUNTER_FILES), (CONTRACT_REQUEST, CONTRACT_FILES)]
)
def test_a_built_in_plan_keeps_files_that_appear_after_planning(tmp_path, request_text, names):
    plan = _local_plan(tmp_path, request_text)
    assert _planned_files(plan) == set(names)
    for name in names:
        (tmp_path / name).write_text("own content\n", encoding="utf-8")

    actions = _apply(plan, tmp_path)

    assert {(tmp_path / name).read_text(encoding="utf-8") for name in names} == {"own content\n"}
    assert [action for action in actions if "Skipped existing file" in action]


@pytest.mark.parametrize(
    ("request_text", "names"), [(COUNTER_REQUEST, COUNTER_FILES), (CONTRACT_REQUEST, CONTRACT_FILES)]
)
def test_a_built_in_plan_still_creates_its_files_in_an_empty_project(tmp_path, request_text, names):
    (tmp_path / "requirements.md").write_text(request_text, encoding="utf-8")

    _apply(_local_plan(tmp_path, request_text), tmp_path)

    assert all((tmp_path / name).stat().st_size > 0 for name in names)
