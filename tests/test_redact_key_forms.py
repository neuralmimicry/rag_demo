"""What ``redact_text`` masks, what has to stay readable, and how long it takes."""

import io
import json
import logging
import time

import pytest

from assistant_pipeline.security.output_guard import _redact_output_text
from refiner import security_utils as su

VALUE = "s3cretValue"
# Put together at run time, so that no scanner takes an example for a leak.
LONG = "a1B2c3D4e5" * 4
AUTH, BEARER, BASIC = "Authorization", "Bearer", "Basic"


def address(scheme, login, host):
    return f"{scheme}://{login}@{host}"


@pytest.mark.parametrize("text, masked", [
    # names in any case, alone or as the end of a longer name
    (f"token={VALUE}", "token=***"),
    (f"Password: {VALUE}", "Password: ***"),
    (f"refresh_token = {VALUE}, user=a", "refresh_token = ***, user=a"),
    (f"clientSecret: {VALUE}", "clientSecret: ***"),
    (f"api-key={VALUE} apiKey={VALUE} x-api-key: {VALUE}", "api-key=*** apiKey=*** x-api-key: ***"),
    (f"passwd={VALUE}; passphrase := {VALUE}", "passwd=***; passphrase := ***"),
    (f"GITHUB_TOKEN={VALUE} SIGNING_KEY={VALUE}", "GITHUB_TOKEN=*** SIGNING_KEY=***"),
    (f"assert token == '{VALUE}'", "assert token == '***'"),
    ("password=pa\"ss'word", "password=***"),
    ("password=--dashes", "password=***"),
    # quoted, with spaces, an escaped quote, or cut before its end
    (f'{{"token": "{VALUE}", "user": "a"}}', '{"token": "***", "user": "a"}'),
    (f"{{'password': '{VALUE} two words', 'user': 'a'}}", "{'password': '***', 'user': 'a'}"),
    (json.dumps({"password": 'one"two', "user": "a"}), '{"password": "***", "user": "a"}'),
    (json.dumps(json.dumps({"token": f"{VALUE} two", "n": 1})), r'"{\"token\": \"***\", \"n\": 1}"'),
    (f'answer {{"access_token":"{VALUE}', 'answer {"access_token":"***'),
    # on a command line
    (f"deploy --password {VALUE} --user a", "deploy --password *** --user a"),
    (f"deploy --token '{VALUE} two' --api-key {VALUE},x -v", "deploy --token '***' --api-key *** -v"),
    (f"deploy --registry-token \"{VALUE}\" -password {VALUE}", 'deploy --registry-token "***" -password ***'),
    (f"['deploy', '--token', '{VALUE}', '-v']", "['deploy', '--token', '***', '-v']"),
    (f"deploy --token={VALUE} -v", "deploy --token=*** -v"),
    # cookie headers, to the end of the line
    (f"Cookie: a={VALUE}; b={VALUE}\nHost: example.org", "Cookie: ***\nHost: example.org"),
    (f"< set-cookie: a={VALUE}, x; Path=/; HttpOnly", "< set-cookie: ***"),
    (f'{{"Cookie": "a={VALUE}; b=2"}}', '{"Cookie": ***'),
    # user:password@ in an address
    (address("https", f"user:{VALUE}", "example.org/a?b=c"), "https://user:***@example.org/a?b=c"),
    (address("db", f"user:p@ss:{VALUE}", "db.example.org:5432/app"), "db://user:***@db.example.org:5432/app"),
    (address("cache", f":{VALUE}", "cache.example.org:6379/0"), "cache://:***@cache.example.org:6379/0"),
    # headers
    (f"{AUTH}: {BEARER} {VALUE}", f"{AUTH}: {BEARER} ***"),
    (f"{{'authorization': '{BASIC} {VALUE}=='}}", f"{{'authorization': '{BASIC} ***'}}"),
    (f"{AUTH}={VALUE}", f"{AUTH}=***"),
    (f"sent bearer {LONG}.x", "sent bearer ***"),
    (f"token: {BEARER} {LONG}", "token: *** ***"),
    # a secret's own form
    *[(f"clone with {prefix}{LONG} failed", "clone with *** failed")
      for prefix in ("ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_", "sk-")],
])
def test_secret_values_are_masked(text, masked):
    assert su.redact_text(text) == masked
    assert su.redact_text(masked) == masked


@pytest.mark.parametrize("text", [
    "tokens=1234 max_tokens: 4096 token_count=7 prompt_tokens: 12 tokens per second: 31",
    '{"max_tokens": 4096, "total_tokens": 12, "token_count": 3, "token_type": "bearer"}',
    "commit 750f24fd1bfc9e31935f21f7aebdfb5435e26073 is merged",
    "image sha256:1520025fd57a3b9e85d08c6891b0f9be8a9647ed4305b40971b7b2578d896082",
    "cache key: jobs/12, sort_key=name, issue key=ABC-12, keys: 4",
    '{"token": null, "password": "", "secret": false} token=None',
    "the token has expired; a password is required",
    "use auth::Token::new and secret::Key",
    "http://example.org:8080/path/a@b and mail user@example.org",
    "http://example.org:8080 and http://user@example.org",
    "pwd=/work/project pass=12 fail=0, cookies: 3",
    "a per-token price, --token-file /run/token, --password-stdin, --max-tokens 4096, --token --verbose",
    "bearer authentication-is-required here",
    "2026-12-31T14:50:27Z step 3: 12 of 40 done",
])
def test_ordinary_text_stays_readable(text):
    assert su.redact_text(text) == text


def test_program_code_in_an_answer_stays_readable():
    code = f'token = read_token()\nheaders = {{"{AUTH}": f"{BEARER} {{token}}"}}\nconnect("{address("db", "user:pass", "localhost")}")'
    assert _redact_output_text(code) == (code, 0)
    assert _redact_output_text(f"API_KEY={VALUE} and ghs_{LONG}") == ("API_KEY=*** and ***", 1)


def test_the_settings_replace_the_defaults(monkeypatch):
    text = f"token={VALUE} TOKEN={VALUE} Order={VALUE} ghp_{LONG} id-77 {address('https', f'user:{VALUE}', 'example.org')}"

    def redacted():
        monkeypatch.setattr(su, "_REDACT_RULES", su._redaction_rules()[0])
        return su.redact_text(text)

    assert redacted() == f"token=*** TOKEN=*** Order={VALUE} *** id-77 https://user:***@example.org"
    monkeypatch.setenv("REFINER_REDACT_KEYS", "Order, ")
    assert redacted() == f"token={VALUE} TOKEN={VALUE} Order=*** *** id-77 https://user:***@example.org"
    monkeypatch.setenv("REFINER_REDACT_PATTERNS", r"id-\d+,([broken")
    assert redacted() == f"token={VALUE} TOKEN={VALUE} Order=*** ghp_{LONG} *** {address('https', f'user:{VALUE}', 'example.org')}"


@pytest.fixture
def log():
    """A logger whose handler has the filter, and what it wrote."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    logger = logging.Logger("redaction-test")
    logger.addHandler(handler)
    su.attach_redaction_filter(logger)
    return logger, stream


def test_a_name_in_the_template_masks_its_argument(log):
    logger, stream = log
    logger.warning("login of %s failed, token=%s, attempt %d", "alice", VALUE, 3)
    logger.warning("%(user)s sent password: %(password)s", {"user": "alice", "password": VALUE})
    logger.warning("request failed: %s", ValueError("no route to " + address("https", f"alice:{VALUE}", "example.org")))
    logger.warning("100%% of %s", "tokens=5")
    assert stream.getvalue().splitlines() == [
        "login of alice failed, token=***, attempt 3",
        "alice sent password: ***",
        "request failed: no route to https://alice:***@example.org",
        "100% of tokens=5",
    ]


def test_a_traceback_is_masked_and_complete(log):
    logger, stream = log
    try:
        raise ConnectionError("no route to " + address("https", f"alice:{VALUE}", "example.org"))
    except ConnectionError:
        logger.exception("request failed")
    logger.warning("no exception here", stack_info=True)
    lines = stream.getvalue().splitlines()
    assert lines[:2] == ["request failed", "Traceback (most recent call last):"]
    assert "ConnectionError: no route to https://alice:***@example.org" in lines
    assert "no exception here" in lines and "Stack (most recent call last):" in lines
    assert VALUE not in stream.getvalue().split("Stack (")[0].rsplit("ConnectionError: ", 1)[1]


def test_arguments_that_do_not_fit_the_template_are_masked_too(log, capsys):
    logger, stream = log
    logger.warning("only %d number", f"token={VALUE}")
    shown = capsys.readouterr().err
    assert "Logging error" in shown and "token=***" in shown
    assert VALUE not in stream.getvalue() and VALUE not in shown


# Texts in which a careless pattern looks at the rest of the line again and again.
LONG_LINES = {
    "one word": "a",
    "names": "token",
    "names and spaces": "token ",
    "a name and spaces": "token" + " " * 5000,
    "assigned spaces": "token=" + " " * 5000,
    "open quotes": 'token="',
    "escaped quotes": 'token=\\"',
    "open single quotes": "token: '",
    "backslashes": "\\",
    "a name and backslashes": "token" + "\\" * 5000,
    "a value of backslashes": 'token="' + "\\" * 5001,
    "equals signs": "token" + "=" * 5000,
    "addresses": "://",
    "addresses without an end": "://a:b",
    "one address": "://a:" + "b" * 5000,
    "at signs": "://a:b@",
    "colons": ":",
    "headers": "authorization: bearer ",
    "header and spaces": "authorization" + " " * 5000,
    "bearer": "bearer ",
    "bearer letters": "bearer " + "a" * 5000,
    "short prefixes": "ghp_",
    "capital names": "TOKEN KEY ",
    "digits": "0123456789",
    "dashes": "-",
    "options": "--token ",
    "options and spaces": "--token" + " " * 5000,
    "long options": "-token" * 800,
    "cookies": "cookie:",
    "cookie and spaces": "cookie:" + " " * 5000,
}


@pytest.mark.parametrize("name", LONG_LINES)
def test_a_very_long_line_takes_little_time(name):
    unit = LONG_LINES[name]
    for text in ((unit * (1_000_000 // len(unit) + 1))[:1_000_000], unit[:6] + unit[-1] * 1_000_000):
        started = time.process_time()
        su.redact_text(text)
        assert time.process_time() - started < 5
