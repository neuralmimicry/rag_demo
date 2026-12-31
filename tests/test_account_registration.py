"""Registration never replaces an existing account, and setup makes one administrator."""

from __future__ import annotations

import threading

import flask
import pytest

if not hasattr(flask.Flask, "test_client"):
    pytest.skip("Flask integration tests require a real Flask runtime", allow_module_level=True)

from account_stores import STORES, open_accounts
from refiner import refiner_web
from refiner.runtime import central_store

PASSWORDS = ("First-Passw0rd-for-tests", "Second-Passw0rd-for-tests")


@pytest.fixture(params=STORES)
def accounts(request, monkeypatch, tmp_path):
    with open_accounts(request.param, tmp_path) as accounts:
        monkeypatch.setattr(refiner_web, "user_store", accounts.users)
        monkeypatch.setattr(refiner_web, "AUTH_MODE", "local")
        monkeypatch.setattr(refiner_web, "SELF_REGISTRATION_ENABLED", True)
        monkeypatch.setattr(refiner_web, "_customers_enabled", lambda: False)
        for name in ("_require_login", "_check_origin", "_enforce_https", "_current_user"):
            monkeypatch.setattr(refiner_web, name, lambda: None)
        for name in ("_touch_user_activity", "_record_identity_event", "_record_login_event", "_audit_event"):
            monkeypatch.setattr(refiner_web, name, lambda *_args, **_kwargs: None)
        monkeypatch.setattr(refiner_web, "_local_identity_payload", lambda user, **_kwargs: {"user": user})
        monkeypatch.setattr(refiner_web, "_issue_sso_token", lambda _user: "sso-token")
        monkeypatch.setattr(refiner_web, "_issue_access_token_payload", lambda _user, **_kwargs: {})
        yield accounts


def _body(username, password):
    return {"username": username, "password": password, "confirm": password, "email": f"{username}@example.test"}


def _post(path, username, password):
    response = refiner_web.app.test_client().post(path, json=_body(username, password))
    return response.status_code, response.get_json().get("error")


def _post_together(monkeypatch, path, people):
    """Send the requests at the same time; each waits for the other before it writes."""
    meet = threading.Barrier(len(people))
    results = {}
    with monkeypatch.context() as patch:
        for module in (refiner_web, central_store):
            original = module.generate_password_hash

            def hash_and_wait(password, original=original):
                hashed = original(password)
                try:
                    meet.wait(timeout=5)
                except threading.BrokenBarrierError:
                    pass
                return hashed

            patch.setattr(module, "generate_password_hash", hash_and_wait)
        threads = [
            threading.Thread(target=lambda person=person: results.update({person: _post(path, *person)}))
            for person in people
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
    return results


def test_second_registration_for_a_name_is_refused(accounts):
    assert _post("/api/setup", "alice", PASSWORDS[0]) == (201, None)
    assert _post("/api/register", "bob", PASSWORDS[0]) == (201, None)
    before = accounts.get("bob")
    assert _post("/api/register", "bob", PASSWORDS[1]) == (409, "user_exists")
    assert accounts.get("bob") == before
    assert accounts.users.verify("bob", PASSWORDS[0]) is True
    assert accounts.users.verify("bob", PASSWORDS[1]) is False


def test_registration_needs_a_whole_address(accounts):
    assert _post("/api/setup", "alice", PASSWORDS[0]) == (201, None)
    client = refiner_web.app.test_client()
    for address in ("bob", "bob@example", "bob@home@example.test", "bob smith@example.test"):
        response = client.post("/api/register", json={**_body("bob", PASSWORDS[0]), "email": address})
        assert (response.status_code, response.get_json()["error"]) == (400, "invalid_email")
    assert accounts.names() == ["alice"]
    response = client.post("/api/register", json={**_body("bob", PASSWORDS[0]), "email": "bob+refiner@mail.example.test"})
    assert response.status_code == 201
    assert accounts.users.get_email("bob") == "bob+refiner@mail.example.test"


@pytest.mark.parametrize("name", ["bob\\smith", "bob smith", "bob.smith", "bo", "b" * 33, "bob\nsmith"])
def test_new_names_use_letters_numbers_underscore_and_dash(accounts, monkeypatch, name):
    pages = []
    monkeypatch.setattr(refiner_web, "render_template", lambda _name, **values: pages.append(values["error"]) or "page")
    client = refiner_web.app.test_client()
    assert _post("/api/setup", name, PASSWORDS[0]) == (400, "invalid_username")
    client.post("/setup", data=_body(name, PASSWORDS[0]))
    assert accounts.names() == []
    assert _post("/api/setup", "alice_B-1", PASSWORDS[0]) == (201, None)
    assert _post("/api/register", name, PASSWORDS[0]) == (400, "invalid_username")
    client.post("/register", data=_body(name, PASSWORDS[0]))
    assert accounts.names() == ["alice_B-1"]
    assert pages == ["Username must be 3-32 chars (letters, numbers, underscore, dash)."] * 2


def test_pattern_for_names_refuses_a_final_newline():
    assert refiner_web.USERNAME_RE.match("bob")
    assert not refiner_web.USERNAME_RE.match("bob\n")


def test_older_account_with_another_name_still_signs_in(accounts):
    accounts.users.create_user("bob\\smith", PASSWORDS[0])
    status, _error = _post("/api/login", "bob\\smith", PASSWORDS[0])
    assert status == 200
    assert _post("/api/login", "bob\\smith", PASSWORDS[1])[0] == 401


def test_two_registrations_at_the_same_moment(accounts, monkeypatch):
    assert _post("/api/setup", "alice", PASSWORDS[0]) == (201, None)
    for name in ("bob", "carol", "dave"):
        results = _post_together(monkeypatch, "/api/register", [(name, password) for password in PASSWORDS])
        assert sorted(results.values()) == [(201, None), (409, "user_exists")]
        for (_name, password), (status, _error) in results.items():
            assert accounts.users.verify(name, password) is (status == 201)


def test_two_setups_at_the_same_moment(accounts, monkeypatch):
    results = _post_together(monkeypatch, "/api/setup", [("alice", PASSWORDS[0]), ("bob", PASSWORDS[1])])
    assert sorted(results.values()) == [(201, None), (409, "setup_not_allowed")]
    winner = next(name for (name, _password), (status, _error) in results.items() if status == 201)
    assert accounts.names() == [winner]
    assert accounts.users.get_role(winner) == "admin"


def test_registration_page_refuses_a_taken_name(accounts, monkeypatch):
    monkeypatch.setattr(refiner_web, "render_template", lambda _name, **values: values["error"] or "no error")
    accounts.users.create_user("alice", PASSWORDS[0], role="admin")
    client = refiner_web.app.test_client()
    response = client.post("/register", data=_body("alice", PASSWORDS[1]))
    assert response.get_data(as_text=True) == "That username is already in use."
    assert accounts.users.verify("alice", PASSWORDS[0]) is True
    assert client.post("/register", data=_body("bob", PASSWORDS[1])).status_code == 302
    assert accounts.users.verify("bob", PASSWORDS[1]) is True


def test_setup_page_does_not_add_a_second_administrator(accounts, monkeypatch):
    accounts.users.create_user("alice", PASSWORDS[0], role="admin")
    has_users = accounts.users.has_users
    answers = iter([False])
    monkeypatch.setattr(accounts.users, "has_users", lambda: next(answers, None) is not False and has_users())
    response = refiner_web.app.test_client().post("/setup", data=_body("bob", PASSWORDS[1]))
    assert response.status_code == 302
    assert "login" in response.headers["Location"]
    assert accounts.names() == ["alice"]


def test_start_continues_when_another_instance_made_the_administrator(accounts, monkeypatch):
    monkeypatch.setenv("REFINER_ADMIN_USER", "alice")
    monkeypatch.setenv("REFINER_ADMIN_PASS", PASSWORDS[1])
    accounts.users.create_user("alice", PASSWORDS[0], role="admin")
    monkeypatch.setattr(accounts.users, "has_users", lambda: False)
    accounts.users.ensure_admin_from_env()
    assert accounts.users.verify("alice", PASSWORDS[0]) is True
    assert accounts.users.verify("alice", PASSWORDS[1]) is False
