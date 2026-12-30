"""The OIDC sign-in: which tokens it accepts, and which account they open.

The provider is a stand-in: RSA keys made for the test run, served through the
HTTP helper Refiner uses. No request leaves the process.

The account tests use the file store. Set ``REFINER_TEST_POSTGRES_DSN`` to a
disposable database to run them on PostgreSQL as well; its ``public`` schema is
wiped before every test.
"""

from __future__ import annotations

import base64
import json
import os
import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import flask
import pytest

if not hasattr(flask.Flask, "test_client"):
    pytest.skip("Flask integration tests require a real Flask runtime", allow_module_level=True)

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from refiner import refiner_web
from refiner.runtime import central_store

ISSUER = "https://idp.example.test"
CLIENT_ID = "refiner-test-client"
MISSING = object()


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _number(value: int) -> str:
    return _b64(value.to_bytes((value.bit_length() + 7) // 8, "big"))


@pytest.fixture(scope="module")
def rsa_keys():
    return {name: rsa.generate_private_key(public_exponent=65537, key_size=2048) for name in ("key-1", "key-2")}


class _Response:
    status_code = 200

    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        return None


class _Provider:
    """Serves discovery, keys, tokens and userinfo, and signs what a test asks for."""

    def __init__(self, keys):
        self._keys = keys
        self.published = ["key-1"]
        self.key_set_requests = 0
        self.key_set_available = True
        self.id_token = ""
        self.userinfo = {}

    def request(self, method, url, **_kwargs):
        if url == f"{ISSUER}/token":
            assert method == "POST"
            return _Response({"id_token": self.id_token, "access_token": "not-used"})
        assert method == "GET"
        if url.endswith("/.well-known/openid-configuration"):
            return _Response(
                {
                    "issuer": ISSUER,
                    "authorization_endpoint": f"{ISSUER}/authorize",
                    "token_endpoint": f"{ISSUER}/token",
                    "userinfo_endpoint": f"{ISSUER}/userinfo",
                    "jwks_uri": f"{ISSUER}/keys",
                }
            )
        if url == f"{ISSUER}/userinfo":
            return _Response(self.userinfo)
        assert url == f"{ISSUER}/keys"
        self.key_set_requests += 1
        if not self.key_set_available:
            raise ConnectionError("the provider does not answer")
        return _Response({"keys": [self._public(name) for name in self.published]})

    def _public(self, name):
        numbers = self._keys[name].public_key().public_numbers()
        return {"kty": "RSA", "kid": name, "n": _number(numbers.n), "e": _number(numbers.e)}

    def sign(self, *, key="key-1", kid=None, **changes):
        claims = {
            "iss": ISSUER,
            "aud": CLIENT_ID,
            "exp": int(time.time()) + 300,
            "sub": "subject-1",
            "email": "person@example.test",
        }
        claims.update(changes)
        claims = {name: value for name, value in claims.items() if value is not MISSING}
        header = {"alg": "RS256", "kid": key if kid is None else kid}
        if header["kid"] is MISSING:
            del header["kid"]
        signed = ".".join(_b64(json.dumps(part).encode("utf-8")) for part in (header, claims))
        signature = self._keys[key].sign(signed.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
        return f"{signed}.{_b64(signature)}"


@pytest.fixture
def provider(rsa_keys, monkeypatch):
    provider = _Provider(rsa_keys)
    monkeypatch.setattr(refiner_web, "_http_request_with_retry", provider.request)
    monkeypatch.setattr(refiner_web, "_OIDC_CACHE", {})
    settings = {
        "OIDC_ENABLED": True,
        "OIDC_EXCHANGE_ENABLED": True,
        "OIDC_ISSUER": ISSUER,
        "OIDC_CLIENT_ID": CLIENT_ID,
        "OIDC_CLIENT_SECRET": "",
        "OIDC_ALLOWED_AUDIENCES": [],
        "OIDC_USE_USERINFO": False,
        "OIDC_REDIRECT_URI": "https://refiner.example.test/oidc/callback",
    }
    for name, value in settings.items():
        monkeypatch.setattr(refiner_web, name, value)
    return provider


@pytest.fixture
def signed_in(monkeypatch):
    """Everyone Refiner signs in, without its user store and event log."""
    people = []
    monkeypatch.setattr(refiner_web, "_customers_enabled", lambda: False)
    monkeypatch.setattr(refiner_web, "_require_login", lambda: None)
    monkeypatch.setattr(refiner_web, "_check_origin", lambda: None)
    monkeypatch.setattr(refiner_web, "_enforce_https", lambda: None)
    monkeypatch.setattr(refiner_web, "_current_user", lambda: None)
    monkeypatch.setattr(refiner_web, "_touch_user_activity", lambda _user: None)
    monkeypatch.setattr(
        refiner_web.user_store, "upsert_external_user", lambda name, **details: people.append((name, details))
    )
    for name in ("_record_identity_event", "_record_login_event", "_audit_event"):
        monkeypatch.setattr(refiner_web, name, lambda *_args, **_kwargs: None)
    monkeypatch.setattr(refiner_web, "_issue_sso_token", lambda _user: "sso-token")
    monkeypatch.setattr(refiner_web, "_issue_access_token_payload", lambda _user, **_kwargs: {})
    return people


@pytest.fixture
def client(provider, signed_in):
    return refiner_web.app.test_client()


def _exchange(client, token, **extra):
    return client.post("/api/oidc/exchange", json={"id_token": token, **extra})


def _assert_refused(client, signed_in, token):
    response = _exchange(client, token)
    assert (response.status_code, response.get_json()) == (401, {"error": "invalid_id_token"})
    assert signed_in == []


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({}, id="string audience"),
        pytest.param({"aud": ["another-client", CLIENT_ID]}, id="audience list"),
        pytest.param({"iss": f"{ISSUER}/"}, id="issuer with a trailing slash"),
        pytest.param({"exp": time.time() + 3600.5}, id="fractional expiry"),
        pytest.param({"kid": MISSING}, id="no key ID"),
    ],
)
def test_complete_token_signs_in(client, provider, signed_in, changes):
    response = _exchange(client, provider.sign(**changes))
    assert response.status_code == 200, response.get_json()
    assert [name for name, _details in signed_in] == ["person@example.test"]


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"iss": MISSING}, id="no issuer"),
        pytest.param({"iss": "https://other.example.test"}, id="wrong issuer"),
        pytest.param({"iss": ""}, id="empty issuer"),
        pytest.param({"aud": MISSING}, id="no audience"),
        pytest.param({"aud": "another-client"}, id="wrong audience"),
        pytest.param({"aud": ""}, id="empty audience"),
        pytest.param({"aud": []}, id="empty audience list"),
        pytest.param({"exp": MISSING}, id="no expiry"),
        pytest.param({"exp": 0}, id="zero expiry"),
        pytest.param({"exp": ""}, id="empty expiry"),
        pytest.param({"exp": str(int(time.time()) + 3600)}, id="expiry as text"),
        pytest.param({"exp": "soon"}, id="expiry not a number"),
        pytest.param({"exp": True}, id="expiry true"),
        pytest.param({"exp": float("nan")}, id="expiry NaN"),
        pytest.param({"exp": int(time.time()) - 3600}, id="expired"),
        pytest.param({"sub": MISSING}, id="no subject"),
        pytest.param({"sub": ""}, id="empty subject"),
        pytest.param({"sub": 1}, id="subject not text"),
    ],
)
def test_incomplete_or_wrong_claim_is_refused(client, provider, signed_in, changes):
    _assert_refused(client, signed_in, provider.sign(**changes))


def test_allowed_audience_is_accepted_beside_the_client_id(client, provider, signed_in, monkeypatch):
    monkeypatch.setattr(refiner_web, "OIDC_ALLOWED_AUDIENCES", ["spa-client"])
    assert _exchange(client, provider.sign(aud="spa-client")).status_code == 200
    assert _exchange(client, provider.sign(aud=CLIENT_ID)).status_code == 200


@pytest.mark.parametrize("setting", ["OIDC_CLIENT_ID", "OIDC_ISSUER"])
def test_missing_setting_refuses_every_token(client, provider, signed_in, monkeypatch, setting):
    monkeypatch.setattr(refiner_web, setting, "")
    _assert_refused(client, signed_in, provider.sign(aud="another-client"))


def test_unknown_key_id_is_refused(client, provider, signed_in):
    _assert_refused(client, signed_in, provider.sign(kid="not-published"))


def test_nothing_turns_off_the_signature_check(client, provider, signed_in, monkeypatch):
    monkeypatch.setattr(refiner_web, "OIDC_SKIP_JWT_VERIFY", True, raising=False)
    _assert_refused(client, signed_in, provider.sign(key="key-2", kid="key-1"))


@pytest.fixture
def clock(monkeypatch):
    """Move Refiner's clock forward."""
    start, offset = time.time(), [0.0]
    monkeypatch.setattr(refiner_web.time, "time", lambda: start + offset[0])

    def advance(seconds=61):
        offset[0] += seconds

    return advance


def test_new_signing_key_is_fetched_once_per_interval(client, provider, signed_in, clock):
    assert _exchange(client, provider.sign()).status_code == 200
    assert provider.key_set_requests == 1

    provider.published = ["key-1", "key-2"]
    # Within the interval Refiner keeps the key set it has.
    assert _exchange(client, provider.sign(key="key-2")).status_code == 401
    assert provider.key_set_requests == 1

    clock()
    assert _exchange(client, provider.sign(key="key-2")).status_code == 200
    assert provider.key_set_requests == 2
    assert _exchange(client, provider.sign(kid="not-published")).status_code == 401
    assert provider.key_set_requests == 2


def test_failed_key_refresh_counts_towards_the_limit(client, provider, signed_in, clock):
    assert _exchange(client, provider.sign()).status_code == 200
    provider.key_set_available = False
    clock()
    for number in range(3):
        assert _exchange(client, provider.sign(kid=f"not-published-{number}")).status_code == 401
    assert provider.key_set_requests == 2
    # The keys fetched before the failure still work.
    assert _exchange(client, provider.sign()).status_code == 200


def test_withdrawn_key_stops_working_when_the_cache_expires(client, provider, signed_in, clock):
    assert _exchange(client, provider.sign()).status_code == 200
    provider.published = ["key-2"]
    clock(refiner_web.OIDC_DISCOVERY_TTL + 1)
    assert _exchange(client, provider.sign()).status_code == 401
    assert _exchange(client, provider.sign(key="key-2")).status_code == 200


@pytest.mark.parametrize(
    ("userinfo", "expected"),
    [
        pytest.param({"sub": "subject-1", "email": "new@example.test"}, "new@example.test", id="same person"),
        pytest.param({"sub": "subject-2", "email": "new@example.test"}, "subject-1", id="another person"),
        pytest.param({"email": "new@example.test"}, "subject-1", id="no subject"),
    ],
)
def test_userinfo_counts_only_for_the_same_subject(client, provider, signed_in, userinfo, expected):
    provider.userinfo = userinfo
    response = _exchange(client, provider.sign(email=MISSING), access_token="access-1")
    assert response.status_code == 200
    assert [name for name, _details in signed_in] == [expected]


def _start_login(client):
    location = urlparse(client.get("/oidc/login").headers["Location"])
    return {name: values[0] for name, values in parse_qs(location.query).items()}


def _callback(client, state):
    client.get("/oidc/callback", query_string={"code": "code-1", "state": state})


def test_callback_accepts_the_nonce_it_sent(client, provider, signed_in):
    sent = _start_login(client)
    provider.id_token = provider.sign(nonce=sent["nonce"])
    _callback(client, sent["state"])
    assert len(signed_in) == 1


@pytest.mark.parametrize("nonce", [MISSING, "", "another-nonce"], ids=["missing", "empty", "wrong"])
def test_callback_refuses_any_other_nonce(client, provider, signed_in, nonce):
    sent = _start_login(client)
    provider.id_token = provider.sign(nonce=nonce)
    _callback(client, sent["state"])
    assert signed_in == []


def test_callback_refuses_a_session_without_a_nonce(client, provider, signed_in):
    sent = _start_login(client)
    with client.session_transaction() as session:
        del session["oidc_nonce"]
    provider.id_token = provider.sign(nonce=sent["nonce"])
    _callback(client, sent["state"])
    assert signed_in == []


def test_extra_parameters_cannot_replace_our_own(client, provider, signed_in, monkeypatch):
    own = (
        "response_type",
        "client_id",
        "redirect_uri",
        "scope",
        "state",
        "nonce",
        "code_challenge",
        "code_challenge_method",
    )
    extras = ",".join(f"{name}=replaced" for name in own)
    monkeypatch.setenv("REFINER_OIDC_EXTRA_PARAMS", f"prompt=login,{extras}")
    sent = _start_login(client)
    assert sent["prompt"] == "login"
    assert sorted(name for name in own if sent.get(name) in (None, "replaced")) == []


class _Accounts:
    """A real, empty user store, and the audit entries written beside it."""

    def __init__(self, users, pool=None):
        self.users = users
        self.pool = pool
        self.audit = []

    def get(self, name):
        if self.pool:
            with self.pool.connection() as conn:
                row = conn.execute("SELECT * FROM nm_users WHERE username = %s", (name,)).fetchone()
            return dict(row) if row else None
        entry = self.users.users.get(name)
        return dict(entry) if entry else None

    def clear(self, name, field):
        if self.pool:
            with self.pool.connection() as conn:
                conn.execute(f"UPDATE nm_users SET {field} = NULL WHERE username = %s", (name,))
        else:
            del self.users.users[name][field]


@pytest.fixture(params=["file", "postgres"])
def accounts(request, client, monkeypatch, tmp_path):
    pool = None
    if request.param == "file":
        accounts = _Accounts(refiner_web.UserStore(str(tmp_path / "users.json")))
    else:
        dsn = os.getenv("REFINER_TEST_POSTGRES_DSN", "").strip()
        if not dsn:
            pytest.skip("REFINER_TEST_POSTGRES_DSN is not set")
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool

        pool = ConnectionPool(dsn, min_size=2, max_size=4, kwargs={"row_factory": dict_row}, open=True)
        with pool.connection() as conn:
            conn.execute("DROP SCHEMA IF EXISTS public CASCADE")
            conn.execute("CREATE SCHEMA public")
            for statement in central_store.SCHEMA_STATEMENTS:
                if "TABLE IF NOT EXISTS nm_users (" in statement or "ALTER TABLE nm_users" in statement:
                    conn.execute(statement)
        accounts = _Accounts(central_store.PostgresUserStore(SimpleNamespace(pool=pool)), pool)
    monkeypatch.setattr(refiner_web, "user_store", accounts.users)
    monkeypatch.setattr(refiner_web, "OIDC_USERNAME_CLAIM", "preferred_username")
    monkeypatch.setattr(
        refiner_web, "_audit_event", lambda action, **entry: accounts.audit.append((action, entry["status"], entry))
    )
    yield accounts
    if pool:
        pool.close()


def _identity(account):
    return tuple(account[key] for key in ("external", "provider", "issuer", "subject"))


def _signed_in_user(client):
    with client.session_transaction() as session:
        return session.get("user")


def test_same_person_gets_the_same_account(client, provider, accounts, monkeypatch):
    monkeypatch.setattr(refiner_web, "OIDC_ADMIN_GROUPS", ["operators"])
    assert _exchange(client, provider.sign(preferred_username="alex")).status_code == 200
    first = accounts.get("alex")
    assert _identity(first) == (True, "oidc", ISSUER, "subject-1")
    assert first["role"] == "user"
    token = provider.sign(preferred_username="alex", iss=f"{ISSUER}/", groups=["operators"], email="new@example.test")
    assert _exchange(client, token).status_code == 200
    second = accounts.get("alex")
    assert _identity(second) == _identity(first)
    assert (second["role"], second["email"]) == ("admin", "new@example.test")
    assert second["created_at"] == first["created_at"]


def _local_account(accounts):
    accounts.users.create_user("alex", "Local-Passw0rd-1", role="user", email="local@example.test")


def _external_account(**changes):
    identity = {"provider": "oidc", "issuer": ISSUER, "subject": "subject-1", **changes}
    return lambda accounts: accounts.users.upsert_external_user("alex", email="other@example.test", **identity)


def _external_account_without(field):
    """An account as an earlier version stored it."""

    def create(accounts):
        _external_account()(accounts)
        accounts.clear("alex", field)

    return create


other_accounts = pytest.mark.parametrize(
    "create",
    [
        pytest.param(_local_account, id="local account"),
        pytest.param(_external_account(subject="subject-2"), id="another subject"),
        pytest.param(_external_account(subject="SUBJECT-1"), id="subject in other case"),
        pytest.param(_external_account(issuer="https://other.example.test"), id="another issuer"),
        pytest.param(_external_account(provider="other"), id="another provider"),
        pytest.param(_external_account_without("subject"), id="no stored subject"),
        pytest.param(_external_account_without("issuer"), id="no stored issuer"),
    ],
)


def _assert_only_refusal(accounts, action):
    assert [(name, status) for name, status, _entry in accounts.audit] == [(action, "failed")]
    assert accounts.audit[0][2]["details"] == {"error": "external_identity_conflict", "username": "alex"}


@other_accounts
def test_exchange_does_not_open_another_account(client, provider, accounts, monkeypatch, create):
    monkeypatch.setattr(refiner_web, "OIDC_ADMIN_GROUPS", ["operators"])
    create(accounts)
    before = accounts.get("alex")
    response = _exchange(client, provider.sign(preferred_username="alex", groups=["operators"]))
    assert (response.status_code, response.get_json()) == (409, {"error": "account_conflict"})
    assert _signed_in_user(client) is None
    assert accounts.get("alex") == before
    _assert_only_refusal(accounts, "oidc_exchange")


@other_accounts
def test_callback_does_not_open_another_account(client, provider, accounts, monkeypatch, create):
    monkeypatch.setattr(refiner_web, "OIDC_ADMIN_GROUPS", ["operators"])
    create(accounts)
    before = accounts.get("alex")
    sent = _start_login(client)
    provider.id_token = provider.sign(nonce=sent["nonce"], preferred_username="alex", groups=["operators"])
    _callback(client, sent["state"])
    assert _signed_in_user(client) is None
    assert accounts.get("alex") == before
    _assert_only_refusal(accounts, "oidc_callback")


def test_two_first_sign_ins_for_one_name(accounts):
    """Whoever is second is refused, however close together the two are."""
    for attempt in range(20):
        name = f"person-{attempt}"
        start = threading.Barrier(2)
        results = {}

        def sign_in(subject, name=name, start=start, results=results):
            start.wait(timeout=10)
            try:
                accounts.users.upsert_external_user(name, provider="oidc", issuer=ISSUER, subject=subject)
                results[subject] = "created"
            except ValueError as exc:
                results[subject] = str(exc)

        threads = [threading.Thread(target=sign_in, args=(subject,)) for subject in ("subject-1", "subject-2")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        assert sorted(results.values()) == ["created", "external_identity_conflict"]
        winner = next(subject for subject, result in results.items() if result == "created")
        assert accounts.get(name)["subject"] == winner


@pytest.mark.parametrize("missing", ["issuer", "subject"])
def test_store_needs_the_whole_identity(accounts, missing):
    with pytest.raises(ValueError, match="external_identity_incomplete"):
        _external_account(**{missing: ""})(accounts)
    assert accounts.get("alex") is None


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        pytest.param({"email_verified": True}, "admin", id="verified"),
        pytest.param({"email_verified": "true"}, "admin", id="verified, as text"),
        pytest.param({}, "user", id="claim missing"),
        pytest.param({"email_verified": False}, "user", id="not verified"),
        pytest.param({"email_verified": "false"}, "user", id="not verified, as text"),
        pytest.param({"email_verified": 1}, "user", id="number"),
        pytest.param({"email_verified": True, "email": "person@other.test"}, "user", id="another domain"),
        pytest.param({"groups": ["operators"]}, "admin", id="admin group"),
    ],
)
def test_admin_domain_needs_a_verified_address(client, provider, signed_in, monkeypatch, changes, expected):
    monkeypatch.setattr(refiner_web, "OIDC_ADMIN_DOMAINS", ["example.test"])
    monkeypatch.setattr(refiner_web, "OIDC_ADMIN_GROUPS", ["operators"])
    assert _exchange(client, provider.sign(**changes)).status_code == 200
    assert [details["role"] for _name, details in signed_in] == [expected]


def test_admin_domain_reads_the_standard_address(client, provider, signed_in, monkeypatch):
    monkeypatch.setattr(refiner_web, "OIDC_ADMIN_DOMAINS", ["example.test"])
    monkeypatch.setattr(refiner_web, "OIDC_EMAIL_CLAIM", "mail")
    token = provider.sign(mail="person@example.test", email="person@other.test", email_verified=True)
    assert _exchange(client, token).status_code == 200
    assert [details["role"] for _name, details in signed_in] == ["user"]


@pytest.mark.parametrize(
    ("userinfo", "expected"),
    [
        pytest.param({"email": "person@example.test"}, "user", id="new address"),
        pytest.param({"email": "person@example.test", "email_verified": True}, "admin", id="new address, verified"),
        pytest.param({"name": "Person"}, "user", id="no address"),
    ],
)
def test_verified_address_from_userinfo(client, provider, signed_in, monkeypatch, userinfo, expected):
    monkeypatch.setattr(refiner_web, "OIDC_ADMIN_DOMAINS", ["example.test"])
    monkeypatch.setattr(refiner_web, "OIDC_USE_USERINFO", True)
    provider.userinfo = {"sub": "subject-1", **userinfo}
    token = provider.sign(email="person@other.test", email_verified=True)
    assert _exchange(client, token, access_token="access-1").status_code == 200
    assert [details["role"] for _name, details in signed_in] == [expected]
