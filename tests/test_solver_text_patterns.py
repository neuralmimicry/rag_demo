"""The solver finds files, lines, symbols and ids in real-looking text."""

import logging
import os
import time

import pytest

from refiner import project_solver, repo_context
from refiner.workflows.delivery import pipeline

TYPESCRIPT = """\
import { client } from "./client";

export class OrderStore {
  constructor(private readonly items: string[]) {}
}

export const loadOrders = async (id: string) => client.get(id);
const LIMIT = 20;
export default function renderOrders() {}
"""

TRACEBACK = """\
Traceback (most recent call last):
  File "{root}/main.py", line 1, in <module>
    import orders
  File "{root}/orders.py", line 3
    return 1
           ^
TabError: inconsistent use of tabs and spaces in indentation
"""

REPAIRABLE = "def total():\n    first = 1\n\treturn first\n"
BROKEN = "def total():\n        first = 1\n\treturn first\n"


def _source(text):
    return project_solver.RequirementSource(
        path="requirements.md", requirements_text=text, requirement_lines=[], todo_lines=[], context_excerpt=""
    )


# --- repository index -------------------------------------------------------


def test_index_of_a_typescript_repository_finds_its_symbols(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "orders.ts").write_text(TYPESCRIPT, encoding="utf-8")
    (tmp_path / "README.md").write_text("# Shop\n", encoding="utf-8")

    index = repo_context.RepoIndex.build(str(tmp_path))

    orders = next(item for item in index.files if item.path == os.path.join("src", "orders.ts"))
    assert orders.symbols == ["LIMIT", "OrderStore", "loadOrders", "renderOrders"]
    assert [item.path for item in index.search("loadOrders fails")] == [os.path.join("src", "orders.ts")]


def test_index_leaves_out_links_that_lead_out_of_the_repository(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (tmp_path / "outside.md").write_text("outside text\n", encoding="utf-8")
    (repo / "inside.md").write_text("inside text\n", encoding="utf-8")
    (repo / "linked.md").symlink_to(tmp_path / "outside.md")
    (repo / "alias.md").symlink_to(repo / "inside.md")

    assert {item.path for item in repo_context.RepoIndex.build(str(repo)).files} == {"inside.md", "alias.md"}


def _fail_to_index(*_args, **_kwargs):
    raise ValueError("unexpected end of pattern")


def test_a_failed_index_is_logged_with_its_error_class(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(repo_context.RepoIndex, "build", _fail_to_index)
    actions = []

    with caplog.at_level(logging.WARNING):
        assert project_solver._build_repo_index(str(tmp_path), actions_log=actions) is None
        focus = pipeline._focus_files_from_failure(str(tmp_path), "TypeError in OrderStore.save")

    assert focus["focus_files"] == []
    assert actions == ["Repo context index failed: ValueError: unexpected end of pattern"]
    assert [record.getMessage().count("ValueError") for record in caplog.records] == [1, 1]


def test_the_index_is_reported_with_its_size(tmp_path):
    (tmp_path / "app.js").write_text("const load = async (id) => id;\n", encoding="utf-8")
    actions = []

    index = project_solver._build_repo_index(str(tmp_path), actions_log=actions)

    assert index.files[0].symbols == ["load"]
    assert actions == ["Repo context index built: 1 files (1 code)."]


# --- paths named in requirements ---------------------------------------------


@pytest.mark.parametrize(
    ("text", "paths"),
    [
        ("see src/app.py and docs/readme.md", ["src/app.py", "docs/readme.md"]),
        ("Change `web/App.tsx`, web/List.jsx and web/api.ts.", ["web/App.tsx", "web/List.jsx", "web/api.ts"]),
        ("Edit config.json (not config.js), then package.json.", ["config.json", "config.js", "package.json"]),
        ("Keep src/app.py.orig, src/app.pyc and notes.md5", []),
        ("https://example.com/docs/readme.md, /etc/app.cfg and ../other/app.py", []),
    ],
)
def test_paths_named_in_requirements(text, paths):
    assert project_solver._extract_explicit_paths(text) == paths


def test_a_long_run_of_path_characters_is_scanned_quickly():
    started = time.monotonic()
    assert project_solver._extract_explicit_paths("a/" * 100_000) == []
    assert pipeline._extract_paths("a/" * 100_000) == []
    assert time.monotonic() - started < 5


def test_files_named_in_requirements_are_shown_to_the_planner(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("LIMIT = 20\n", encoding="utf-8")

    excerpts = project_solver._collect_explicit_file_excerpts(
        _source("Raise the limit in src/app.py and src/missing.py"), str(tmp_path)
    )

    assert excerpts == [("src/app.py", "L1: LIMIT = 20")]


def test_every_named_file_gets_whole_lines_within_the_section_limit(tmp_path):
    long_file = "\n".join(f"L{n}: value_{n} = {n}" for n in range(1, 400))
    generated = "L1: " + "x" * 50_000

    text = project_solver._render_explicit_excerpts([("a.py", long_file), ("b.js", generated), ("c.md", "L1: # Title")])

    assert len(text.strip()) <= project_solver.EXPLICIT_EXCERPTS_MAX_CHARS
    assert "- a.py:\nL1: value_1 = 1\nL2: value_2 = 2\n" in text
    assert "- b.js:\n... (truncated)\n- c.md:\nL1: # Title" in text
    known = set(long_file.splitlines()) | {"- a.py:", "- b.js:", "- c.md:", "L1: # Title", "... (truncated)"}
    assert set(text.strip().splitlines()[1:]) <= known
    assert project_solver._render_explicit_excerpts([]) == ""


def test_naming_files_does_not_select_a_built_in_plan(tmp_path):
    named = project_solver._classify_local_intent(_source("Check test_contract.py against the contract"), str(tmp_path))

    assert named["paths"] == ["test_contract.py", "requirements.md"]
    assert named["confidence"] == pytest.approx(2 / 3)


@pytest.mark.parametrize("lead", ["This is wrong in", "Update", "Replace the full file"])
def test_code_quoted_in_requirements_is_not_written_into_the_file(tmp_path, lead):
    (tmp_path / "config.yaml").write_text("limit: 20\n", encoding="utf-8")
    source = _source(
        f"The config is yaml, not json or toml. {lead} config.yaml:\n```yaml\nlimit: twenty\n```\nIt must be a number."
    )
    intent = project_solver._classify_local_intent(source, str(tmp_path))
    assert intent["intent"] == "config_update"
    assert intent["paths"] == ["config.yaml", "requirements.md"]
    assert intent["confidence"] == 1.0

    plan = project_solver._build_local_plan_from_intent(
        intent, source, str(tmp_path), {"languages": [], "build_systems": []}, allow_run=True
    )

    assert plan is None


# --- indentation repair --------------------------------------------------------


def _repair(project_root, output):
    actions = []
    steps = project_solver._build_indentation_recovery_steps(
        [{"command": "python main.py", "workdir": ".", "stdout": "", "stderr": output}],
        project_root=str(project_root),
        actions_log=actions,
    )
    return steps, actions


def test_indentation_repair_changes_only_the_file_with_the_error(tmp_path):
    main = "import orders   \nTABLE = '''\n\tcell\n'''\n"
    (tmp_path / "main.py").write_text(main, encoding="utf-8")
    (tmp_path / "orders.py").write_text(REPAIRABLE, encoding="utf-8")

    steps, _actions = _repair(tmp_path, TRACEBACK.format(root=tmp_path))

    assert (tmp_path / "orders.py").read_text(encoding="utf-8") == "def total():\n    first = 1\n    return first\n"
    assert (tmp_path / "main.py").read_text(encoding="utf-8") == main
    assert [step["command"] for step in steps] == ["python main.py"]


@pytest.mark.parametrize("text", [BROKEN, "def total():\n    return 1   \n"])
def test_indentation_repair_leaves_a_file_it_cannot_repair_or_need_not(tmp_path, text):
    (tmp_path / "orders.py").write_text(text, encoding="utf-8")

    steps, actions = _repair(tmp_path, TRACEBACK.format(root=tmp_path))

    assert (tmp_path / "orders.py").read_text(encoding="utf-8") == text
    assert steps is None
    assert actions == []


def test_indentation_repair_stays_in_the_project(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (tmp_path / "orders.py").write_text(REPAIRABLE, encoding="utf-8")

    steps, _actions = _repair(project, TRACEBACK.format(root=tmp_path))

    assert steps is None
    assert (tmp_path / "orders.py").read_text(encoding="utf-8") == REPAIRABLE


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("if True:\n    a = 1\n\tb = 2  \n", "if True:\n    a = 1\n    b = 2\n"),
        ("if True:\n\\ta = 1\n", "if True:\n    a = 1\n"),
        ("RULE = '''\nall:\n\tmake  \n'''\n", "RULE = '''\nall:\n\tmake\n'''\n"),
        ("if True:\n\ta = 1\n", "if True:\n\ta = 1\n"),
        ("def broken(:\n\ta = 1\n", "def broken(:\n\ta = 1\n"),
    ],
)
def test_tabs_become_spaces_only_when_the_code_does_not_parse(text, expected):
    assert project_solver._normalize_python_indentation(text) == expected


# --- requirements.txt --------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "packages"),
    [
        ("requests[socks], ruamel.yaml", ["requests[socks]", "ruamel.yaml"]),
        ("requests, flask", ["requests", "flask"]),
        ("requests[socks,security], flask", None),
        ("requests[], flask", None),
    ],
)
def test_packages_on_one_line(line, packages):
    assert project_solver._split_multi_requirements_line(line) == packages


# --- failure hints of the delivery pipeline ----------------------------------


def test_ids_paths_and_symbols_of_a_failure():
    assert pipeline._extract_req_ids("covers REQ-12, req-3 and GLOBAL-REQ-001") == ["GLOBAL-REQ-001", "REQ-12", "req-3"]
    assert pipeline._extract_paths("src/app.py:12: error\nweb/App.tsx:7:3 - error TS2322\nsrc/app.py:40: note") == [
        {"path": "src/app.py", "line": "12"},
        {"path": "web/App.tsx", "line": "7"},
    ]
    assert pipeline._extract_symbol_hints("TypeError in OrderStore.save at App") == ["OrderStore", "TypeError"]


def test_a_failure_shows_the_named_lines(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("".join(f"line{n} = {n}\n" for n in range(1, 21)), encoding="utf-8")

    focus = pipeline._focus_files_from_failure(str(tmp_path), "src/app.py:12: AssertionError")

    assert focus["focus_files"][0] == {
        "path": "src/app.py",
        "line": 12,
        "excerpt": "\n".join(f"line{n} = {n}" for n in range(9, 15)),
    }


def test_a_failure_never_shows_a_file_outside_the_project(tmp_path):
    project = tmp_path / "project"
    (project / "src").mkdir(parents=True)
    (tmp_path / "secret.py").write_text("outside text\n", encoding="utf-8")
    (project / "src" / "link.py").symlink_to(tmp_path / "secret.py")
    (project / "src" / "app.py").write_text("inside text\n", encoding="utf-8")
    failure = "\n".join(
        [
            f"{tmp_path}/secret.py:1: error",
            "../secret.py:1: error",
            "src/../../secret.py:1: error",
            "src/link.py:1: error",
            f"{project}/src/app.py:1: error",
        ]
    )

    focus = pipeline._focus_files_from_failure(str(project), failure)

    assert focus["focus_files"] == [{"path": "src/app.py", "line": 1, "excerpt": "inside text"}]


def test_failure_hints_list_a_file_once_and_cap_long_lines(tmp_path):
    (tmp_path / "bundle.js").write_text(
        "class OrderStore{} class OrderList{} " + "x" * 50_000 + "\n", encoding="utf-8"
    )

    focus = pipeline._focus_files_from_failure(str(tmp_path), "OrderStore and OrderList failed, bundle.js:1: error")
    hinted = pipeline._focus_files_from_failure(str(tmp_path), "OrderStore and OrderList failed")

    assert [item["path"] for item in focus["focus_files"]] == ["bundle.js"]
    assert [item["path"] for item in hinted["focus_files"]] == ["bundle.js"]
    assert max(len(item["excerpt"]) for item in focus["focus_files"] + hinted["focus_files"]) <= 243
