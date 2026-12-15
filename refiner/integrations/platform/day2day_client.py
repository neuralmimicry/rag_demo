"""Forward spoken turns addressed to Athena to a Day2Day server.

Refiner stays the single public Alexa and Google Home gateway. When a
verified voice turn starts with one of the Day2Day wake words (``athena``
by default) the rest of the sentence is posted, server to server, to
Day2Day's ``POST /api/voice/turn`` and Day2Day's reply is spoken back.
Everything else keeps going to Aaron or the capture inbox as before.

Day2Day maps the Refiner username to one of its own logins (its
``[[voice.links]]`` table) and decides whether the turn is about home or
the company. It answers within about six seconds; a longer job gets a
holding reply and the answer is left in Day2Day instead.

Environment:

``REFINER_DAY2DAY_URL``
    Base URL of the Day2Day server, e.g. ``https://day2day.internal``.
    Unset means the bridge is off.
``REFINER_DAY2DAY_TOKEN``
    The service token. Day2Day stores only its SHA-256
    (``[voice] token_sha256``).
``REFINER_DAY2DAY_WAKE_WORDS``
    Comma-separated wake words, default ``athena``.
``REFINER_DAY2DAY_TIMEOUT``
    Seconds to wait for Day2Day, default 7 (Alexa allows about 8).
"""

from __future__ import annotations

import os
import re
from typing import Any, Optional, Sequence

FALLBACK_REPLY = "Sorry, Athena isn't answering just now."
NOT_LINKED_REPLY = "Your account isn't linked to Athena yet."
_MAX_TEXT = 2000


class Day2DayVoiceBridge:
    """Sends wake-word turns to Day2Day and returns the reply to speak."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        wake_words: Sequence[str] = ("athena",),
        timeout: float = 7.0,
        session: Any = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token.strip()
        words = [w.strip().lower() for w in wake_words if w and w.strip()]
        self.wake_words = tuple(words) or ("athena",)
        self.timeout = min(max(1.0, float(timeout)), 7.5)
        self._session = session
        alternatives = "|".join(re.escape(w) for w in sorted(self.wake_words, key=len, reverse=True))
        # "Athena, ...", "hey Athena ...", "ask Athena to ...", "tell Athena that ..."
        self._pattern = re.compile(
            rf"^\s*(?:(?:hey|hi|ok|okay|ask|tell)\s+)?(?:{alternatives})\b[\s,.:;!?-]*(?:(?:to|that)\s+)?(?P<rest>.*)$",
            re.IGNORECASE | re.DOTALL,
        )

    @classmethod
    def from_env(cls) -> Optional["Day2DayVoiceBridge"]:
        """Build the bridge from the environment; None when not configured."""
        base_url = (os.getenv("REFINER_DAY2DAY_URL") or "").strip()
        token = (os.getenv("REFINER_DAY2DAY_TOKEN") or "").strip()
        if not base_url or not token:
            return None
        words = (os.getenv("REFINER_DAY2DAY_WAKE_WORDS") or "athena").split(",")
        try:
            timeout = float(os.getenv("REFINER_DAY2DAY_TIMEOUT") or 7)
        except ValueError:
            timeout = 7.0
        return cls(base_url, token, wake_words=words, timeout=timeout)

    def match(self, text: str) -> Optional[str]:
        """The request without its wake word, or None if it isn't for Athena."""
        found = self._pattern.match(text or "")
        if not found:
            return None
        return found.group("rest").strip()

    def turn(self, user: str, text: str, channel: str) -> str:
        """Ask Day2Day and return what to say. Never raises."""
        session = self._session
        if session is None:
            import requests  # deferred so the module imports without it

            session = requests
        try:
            resp = session.post(
                f"{self.base_url}/api/voice/turn",
                json={"user": str(user), "text": text[:_MAX_TEXT], "channel": channel},
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=self.timeout,
            )
        except Exception:
            return FALLBACK_REPLY
        status = int(getattr(resp, "status_code", 0) or 0)
        if status == 403:
            return NOT_LINKED_REPLY
        if status != 200:
            return FALLBACK_REPLY
        try:
            body = resp.json()
        except Exception:
            return FALLBACK_REPLY
        reply = body.get("reply") if isinstance(body, dict) else None
        reply = str(reply or "").strip()
        return reply or FALLBACK_REPLY


def forward_if_addressed(
    bridge: Optional[Day2DayVoiceBridge], user: str, text: str, channel: str
) -> Optional[str]:
    """Day2Day's reply when the turn is for Athena, otherwise None."""
    if bridge is None:
        return None
    rest = bridge.match(text)
    if rest is None:
        return None
    if not rest:
        return "Yes? What would you like Athena to do?"
    return bridge.turn(user, rest, channel)
