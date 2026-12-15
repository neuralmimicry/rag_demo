from refiner.integrations.platform.day2day_client import (
    FALLBACK_REPLY,
    NOT_LINKED_REPLY,
    Day2DayVoiceBridge,
    forward_if_addressed,
)


class _Resp:
    def __init__(self, status, body=None, bad_json=False):
        self.status_code = status
        self._body = body
        self._bad = bad_json

    def json(self):
        if self._bad:
            raise ValueError("not json")
        return self._body


class _Session:
    def __init__(self, resp=None, exc=None):
        self.resp = resp
        self.exc = exc
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.exc:
            raise self.exc
        return self.resp


def _bridge(session, **kw):
    return Day2DayVoiceBridge("https://d2d.example/", "s3cret", session=session, **kw)


def test_wake_word_is_stripped_and_turn_is_posted():
    session = _Session(_Resp(200, {"reply": "Bin day is Thursday."}))
    bridge = _bridge(session)
    reply = forward_if_addressed(bridge, "alex", "Ask Athena when is bin day", "alexa")
    assert reply == "Bin day is Thursday."
    url, kwargs = session.calls[0]
    assert url == "https://d2d.example/api/voice/turn"
    assert kwargs["json"] == {"user": "alex", "text": "when is bin day", "channel": "alexa"}
    assert kwargs["headers"]["Authorization"] == "Bearer s3cret"
    assert kwargs["timeout"] <= 7.5


def test_other_turns_are_left_alone():
    session = _Session(_Resp(200, {"reply": "x"}))
    bridge = _bridge(session)
    assert forward_if_addressed(bridge, "alex", "Aaron, what's on today", "alexa") is None
    assert forward_if_addressed(bridge, "alex", "buy milk athena", "alexa") is None
    assert forward_if_addressed(bridge, "alex", "athenaeum opening hours", "alexa") is None
    assert forward_if_addressed(None, "alex", "athena hello", "alexa") is None
    assert session.calls == []


def test_match_variants_and_custom_wake_words():
    bridge = _bridge(_Session(), wake_words=["athena", "day two day"])
    assert bridge.match("Athena, add eggs to the shopping list") == "add eggs to the shopping list"
    assert bridge.match("hey athena: what's for tea?") == "what's for tea?"
    assert bridge.match("tell Athena that Mia has a dentist on Friday") == "Mia has a dentist on Friday"
    assert bridge.match("Day two day what bills are due") == "what bills are due"
    assert bridge.match("Athena") == ""


def test_bare_wake_word_prompts_without_calling():
    session = _Session(_Resp(200, {"reply": "x"}))
    reply = forward_if_addressed(_bridge(session), "alex", "Athena", "google_home")
    assert reply and "Athena" in reply
    assert session.calls == []


def test_failures_fall_back_to_a_spoken_apology():
    assert _bridge(_Session(exc=TimeoutError())).turn("a", "hi", "alexa") == FALLBACK_REPLY
    assert _bridge(_Session(_Resp(500, {"error": "x"}))).turn("a", "hi", "alexa") == FALLBACK_REPLY
    assert _bridge(_Session(_Resp(401, {"error": "x"}))).turn("a", "hi", "alexa") == FALLBACK_REPLY
    assert _bridge(_Session(_Resp(200, bad_json=True))).turn("a", "hi", "alexa") == FALLBACK_REPLY
    assert _bridge(_Session(_Resp(200, {"reply": ""}))).turn("a", "hi", "alexa") == FALLBACK_REPLY
    assert _bridge(_Session(_Resp(403, {"error": "x"}))).turn("a", "hi", "alexa") == NOT_LINKED_REPLY


def test_from_env(monkeypatch):
    monkeypatch.delenv("REFINER_DAY2DAY_URL", raising=False)
    monkeypatch.delenv("REFINER_DAY2DAY_TOKEN", raising=False)
    assert Day2DayVoiceBridge.from_env() is None
    monkeypatch.setenv("REFINER_DAY2DAY_URL", "http://d2d:8080")
    monkeypatch.setenv("REFINER_DAY2DAY_TOKEN", "t")
    monkeypatch.setenv("REFINER_DAY2DAY_WAKE_WORDS", "Athena, Hestia")
    monkeypatch.setenv("REFINER_DAY2DAY_TIMEOUT", "30")
    bridge = Day2DayVoiceBridge.from_env()
    assert bridge is not None
    assert bridge.wake_words == ("athena", "hestia")
    assert bridge.timeout == 7.5
    assert bridge.match("hestia, hello") == "hello"
