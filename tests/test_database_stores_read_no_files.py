"""With a database, to-dos, schedules and session rooms are read from the database only."""

import copy
import json
import os
import subprocess
import sys
import textwrap

import flask
import pytest

HAS_REAL_FLASK = hasattr(flask.Flask, "test_client")
if HAS_REAL_FLASK:
    from refiner import refiner_web  # noqa: E402

pytestmark = pytest.mark.skipif(not HAS_REAL_FLASK, reason="Flask-backed Refiner tests require a real Flask runtime")

PAST = "2020-01-01T00:00:00+00:00"
TODO = {"version": 2, "items": [{"id": "t1", "text": "From a file", "status": "todo"}]}
SCHEDULE = {
    "version": 1,
    "items": [{"id": "s1", "user": "alice", "todo_id": "t1", "run_at": PAST, "status": "scheduled",
               "route_override": {"target": "job", "payload": {"workflow": "project_solver"}}}],
}
ROOM = {"room_id": "r1", "job_id": "j1", "updated_at": PAST, "events": [{"type": "chat", "user": "alice"}]}


class Documents:
    """One table with one row; ``answer`` is the row's content, or the error that the database gives."""

    def __init__(self, answer=None):
        self.answer = answer
        self.read_only = False
        self.written = []

    def read(self, *_args, **_kwargs):
        if isinstance(self.answer, Exception):
            raise self.answer
        return copy.deepcopy(self.answer)  # as from a table: nobody changes the row by changing what was read

    def write(self, *args, **_kwargs):
        if isinstance(self.answer, Exception) or self.read_only:
            raise ConnectionError("gone")
        self.written.append(args)

    load = load_user = load_room = read
    write_user = write_room = persist_snapshot = write

    def list_rooms(self, **_kwargs):
        return [self.read()] if self.read() else []


def _stores(tmp_path, answer):
    """The three stores over the same database, each with a file of an installation without one in its folder."""
    for folder, name, content in (("todos", "alice", TODO), ("schedules", "schedules", SCHEDULE), ("rooms", "r1", ROOM)):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / f"{name}.json").write_text(json.dumps(content))
    documents = Documents(answer)
    return documents, {
        "todo": refiner_web.PostgresTodoStore(str(tmp_path / "todos"), documents, claim_ttl_sec=300, retention_days=0),
        "schedule": refiner_web.PostgresScheduleStore(str(tmp_path / "schedules"), documents, claim_ttl_sec=120),
        "room": refiner_web.PostgresSessionHistoryStore(str(tmp_path / "rooms"), documents),
    }


READS = {
    "todo": lambda store: store.list_items("alice"),
    "schedule": lambda store: store.list_due(limit=10),
    "room": lambda store: store.load("r1"),
    "rooms": lambda store: store.list_rooms(limit=10),
}
WRITES = {
    "todo": lambda store: store.add_item("alice", "New", source="manual", device="web", defer_until_idle=False),
    "schedule": lambda store: store.create(user="alice", todo_id="t2", run_at=PAST),
    "room": lambda store: store.append_event("r1", {"type": "chat", "user": "alice", "ts": PAST}),
    "snapshot": lambda store: store.persist_snapshot("r1", {"room_id": "r1"}),
}
STORE_OF = {"rooms": "room", "snapshot": "room"}


def _files(tmp_path):
    return {str(path): path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}


def test_without_a_database_the_files_are_used(tmp_path):
    _stores(tmp_path, None)
    assert refiner_web.TodoStore(str(tmp_path / "todos"), retention_days=0).get_item("alice", "t1")
    assert refiner_web.ScheduleStore(str(tmp_path / "schedules")).list_due(limit=10)
    assert refiner_web.SessionHistoryStore(str(tmp_path / "rooms")).load("r1")


@pytest.mark.parametrize("row", [None, {}, {"items": "damaged"}, {"items": None}], ids=["missing", "empty", "text", "null"])
@pytest.mark.parametrize("read", sorted(READS))
def test_a_missing_or_damaged_row_does_not_lead_to_the_file(tmp_path, read, row):
    documents, stores = _stores(tmp_path, row)
    found = READS[read](stores[STORE_OF.get(read, read)])
    assert found == {"todo": [], "schedule": [], "room": row, "rooms": [row] if row else []}[read]
    assert not [args for args in documents.written if any(f'"{name}"' in json.dumps(args) for name in ("t1", "s1", "j1"))]


@pytest.mark.parametrize("action", sorted(READS) + [f"write {name}" for name in sorted(WRITES)])
def test_no_answer_is_an_error_and_never_a_file(tmp_path, action, caplog):
    _documents, stores = _stores(tmp_path, ConnectionError("host=secret-host password=hidden"))
    before = _files(tmp_path)
    name = action.replace("write ", "")
    with pytest.raises(refiner_web.StoreUnavailable):
        (WRITES if action.startswith("write ") else READS)[name](stores[STORE_OF.get(name, name)])
    assert _files(tmp_path) == before
    assert "the database did not answer (ConnectionError)" in caplog.text
    assert "secret-host" not in caplog.text and "hidden" not in caplog.text


@pytest.mark.parametrize("name", sorted(WRITES))
def test_what_the_database_does_not_take_goes_into_no_file(tmp_path, name):
    documents, stores = _stores(tmp_path, None)
    documents.read_only = True
    before = _files(tmp_path)
    with pytest.raises(refiner_web.StoreUnavailable):
        WRITES[name](stores[STORE_OF.get(name, name)])
    assert _files(tmp_path) == before


def test_a_room_is_written_into_the_database(tmp_path):
    documents, stores = _stores(tmp_path, None)
    before = _files(tmp_path)
    stores["room"].append_event("r1", {"type": "chat", "user": "bob", "ts": PAST})
    [(room_id, data)] = documents.written
    assert (room_id, [event["user"] for event in data["events"]]) == ("r1", ["bob"])
    assert _files(tmp_path) == before


@pytest.mark.parametrize("answer", [None, {"items": "damaged"}, ConnectionError("x")], ids=["missing", "damaged", "no answer"])
def test_the_scheduler_starts_nothing_from_a_file(tmp_path, monkeypatch, answer):
    _documents, stores = _stores(tmp_path, answer)
    todos = refiner_web.PostgresTodoStore(str(tmp_path / "todos"), Documents(TODO), claim_ttl_sec=300, retention_days=0)
    assert todos.get_item("alice", "t1")  # the to-do is in the database, its schedule only in a file
    started = []
    subtasks = refiner_web.SubtaskManager(workers=1, max_queue=4, task_ttl_sec=600)
    monkeypatch.setattr(subtasks, "submit", lambda **kwargs: started.append(kwargs))
    scheduler = refiner_web.TodoScheduler(
        schedule_store=stores["schedule"], todo_store=todos, subtask_manager=subtasks, poll_sec=60,
        execution_timeout_sec=30, orphan_ttl_sec=120,
    )
    if isinstance(answer, Exception):
        with pytest.raises(refiner_web.StoreUnavailable):
            scheduler.run_once()
    else:
        scheduler.run_once()
    assert started == []


def test_the_scheduler_goes_on_when_the_database_answers_again(tmp_path, monkeypatch, caplog):
    documents, stores = _stores(tmp_path, ConnectionError("x"))
    scheduler = refiner_web.TodoScheduler(
        schedule_store=stores["schedule"], todo_store=stores["todo"],
        subtask_manager=refiner_web.SubtaskManager(workers=1, max_queue=4, task_ttl_sec=600), poll_sec=60,
        execution_timeout_sec=30, orphan_ttl_sec=120,
    )
    rounds = []

    def wait(_seconds):
        rounds.append(1)
        documents.answer = None
        if len(rounds) == 2:
            scheduler._stop_event.set()

    monkeypatch.setattr(scheduler._stop_event, "wait", wait)
    scheduler._loop()
    assert len(rounds) == 2
    assert caplog.text.count("the database did not answer") == 1 and "Traceback" not in caplog.text


def test_a_room_goes_on_without_the_database(tmp_path, monkeypatch):
    _documents, stores = _stores(tmp_path, ConnectionError("x"))
    monkeypatch.setattr(refiner_web, "session_history", stores["room"])
    room = refiner_web.WorkspaceSession("r1", "j1", None, "alice")
    listener = room.add_listener()
    room.join("alice", "owner")
    assert listener.get_nowait()["payload"]["participants"][0]["user"] == "alice"


@pytest.mark.parametrize("path", ["/api/todos", "/api/todos/next", "/api/sessions/r1"])
def test_a_page_says_that_the_database_did_not_answer(tmp_path, monkeypatch, path):
    _documents, stores = _stores(tmp_path, ConnectionError("host=secret-host"))
    monkeypatch.setattr(refiner_web, "todo_store", stores["todo"])
    monkeypatch.setattr(refiner_web, "session_history", stores["room"])
    monkeypatch.setattr(refiner_web, "session_store", refiner_web.SessionStore())
    monkeypatch.setattr(refiner_web, "_current_user", lambda: "alice")
    monkeypatch.setattr(refiner_web.user_store, "has_users", lambda: True)
    with refiner_web.app.test_client() as client:
        with client.session_transaction() as sess:
            sess["user"] = "alice"
        answer = client.get(path)
    assert (answer.status_code, answer.get_json()["error"]) == (503, "store_unavailable")
    assert "secret-host" not in answer.get_data(as_text=True)


@pytest.mark.parametrize("configured", [True, False])
def test_a_database_that_was_not_opened_at_the_start(tmp_path, configured):
    """A start without an answer from the configured database is no installation without a database."""
    for folder, name, content in (("todos", "alice", TODO), ("schedules", "schedules", SCHEDULE), ("sessions", "r1", ROOM)):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / f"{name}.json").write_text(json.dumps(content))
    env = {name: value for name, value in os.environ.items() if not name.startswith(("REFINER_", "GITHUB_", "GH_"))}
    env |= {"REFINER_JOB_DIR": str(tmp_path), "REFINER_AUTH_DB_INIT_ATTEMPTS": "1"}
    if configured:
        env["REFINER_AUTH_DB_DSN"] = "dbname=none"
    done = subprocess.run(
        [sys.executable, "-c", textwrap.dedent("""
            import logging
            logging.basicConfig(level=logging.INFO)
            from refiner.runtime import central_store
            def silent(*_args, **_kwargs):
                raise ConnectionError("no answer")
            central_store.PostgresCentralStore = silent
            from refiner import refiner_web as web
            assert web.CENTRAL_STORE is None
            for name, read in (
                ("todo", lambda: web.todo_store.get_item("alice", "t1")),
                ("schedule", lambda: web.schedule_store.list_due(limit=10)),
                ("room", lambda: web.session_history.load("r1")),
            ):
                try:
                    print(name, "file" if read() else "nothing")
                except web.StoreUnavailable:
                    print(name, "no answer")
        """)],
        env=env, capture_output=True, text=True, timeout=120,
    )
    want = "no answer" if configured else "file"
    assert done.stdout.split("\n")[:3] == [f"todo {want}", f"schedule {want}", f"room {want}"], done.stderr[-2000:]
    line = "files that are not used with a database: to-dos 1, schedules 1, session rooms 1"
    assert (line in done.stderr) is configured
