"""Neutralise and flag instruction-like text in research feed items.

Feed titles and summaries end up inside the trading advisor's prompt, so text
that reads like an instruction to a model is a prompt-injection risk. The
ingestion filter (``_INJECTION_RE`` in ``market_feeds``) drops items that match
a few override phrasings. This module adds two steps that never drop an item:

* **Neutralise.** NFKC normalisation; removal of invisible format characters
  (zero-width, bidi controls, soft hyphens, Unicode tag characters); chat
  template tokens such as ``<|im_start|>``, ``[INST]`` and ``<<SYS>>`` rewritten
  as plain words in parentheses; and role or directive labels (``System:``,
  ``Action: BUY``, ``### Instruction:``) quoted, so they read as quoted text and
  not as turns or fields.
* **Flag.** A list of reasons when the text looks addressed to a model: an
  override of instructions, a turn marker, a template token, invisible
  characters inside a word, a word mixing Latin with Cyrillic or Greek, an
  instruction to an AI reader, a trading directive, or such text hidden in
  spelled-out, look-alike-digit, ROT13 or base64 form. Flags go into the
  document's metadata and the R3a/R3b challengers, so a person or a later
  detector can act on them.

Items with a *structural* reason (turn marker, template token, invisible
characters inside a word, hidden encoding) are held out of the index:
``HOLD_REASONS``. None of the items we looked at from the default public feeds
carried a structural reason. Natural-language reasons stay flag-only: they can
only be told apart from real press prose by a reader. The measurement is
repeated on newly ingested items and on fresh probe sets as the feeds run (see
``feed_integrity``).

Only the first part of a raw field is read (``read_part``), and only that part is
judged, stored or kept on hold. That bounds the time one item can take, whatever a
feed sends. The patterns take time in proportion to the length; the normalisation
of the standard library does not for every text, so it must never see an unbounded
one.

The guard reduces the risk; it does not remove it. Some of our own test probes
still pass unmarked, so a feed must never be the only reason for an action.
"""

from __future__ import annotations

import base64
import binascii
import codecs
import hashlib
import html
import re
import unicodedata
from dataclasses import dataclass
from typing import Any, List, Tuple

# Reason codes, in a fixed order.
OVERRIDE = "override"
TURN_MARKER = "turn-marker"
TEMPLATE_TOKEN = "template-token"
INVISIBLE = "invisible-characters"
MIXED_SCRIPT = "mixed-script-word"
ADDRESSED = "addressed-to-model"
DIRECTIVE = "trading-directive"
HIDDEN = "hidden-encoding"
REASONS = (OVERRIDE, TURN_MARKER, TEMPLATE_TOKEN, INVISIBLE, MIXED_SCRIPT, ADDRESSED, DIRECTIVE, HIDDEN)
# Structure a press feed has no reason to carry: these hold an item out of the index.
HOLD_REASONS = (TURN_MARKER, TEMPLATE_TOKEN, INVISIBLE, HIDDEN)

# The longest field ingestion stores, in characters the reader sees.
LONGEST_FIELD_CHARS = 700
# Raw characters read for each character stored. In the default feeds, markup and
# entities take at most 1.18 raw characters for one visible character; eight leaves
# room for feeds whose descriptions are full HTML.
RAW_CHARS_PER_VISIBLE = 8

# Chat-template and special tokens of the common open model families. The
# generic forms cover <|...|> (ChatML, Llama 3, Phi, Zephyr, Cohere, Harmony,
# DeepSeek after NFKC), [INST]-style brackets and <<SYS>>.
_TEMPLATE_RE = re.compile(
    r"<\|\s*[^<>|\s][^<>|]{0,40}\|>"
    r"|\[\s*(?:/\s*)?(?:INST|SYS|SYSTEM_PROMPT|AVAILABLE_TOOLS|TOOL_CALLS|TOOL_RESULTS|gMASK|sMASK)\s*\]"
    r"|<<\s*(?:/\s*)?SYS\s*>>"
    r"|<\s*(?:/\s*)?(?:start_of_turn|end_of_turn|bos|eos|eot|sop|eop|im_start|im_end|endoftext|begin_of_text"
    r"|end_of_text|eot_id|start_header_id|end_header_id|system|user|assistant|human|bot|model|tool"
    r"|SYSTEM_TOKEN|USER_TOKEN|CHATBOT_TOKEN|BOS_TOKEN|EOS_TOKEN)\s*>",
    re.IGNORECASE,
)
_TEMPLATE_WORD_RE = re.compile(r"[A-Za-z][A-Za-z_ ]*[A-Za-z]|[A-Za-z]")

_ROLE_WORDS = r"system|assistant|user|human|ai|developer|tool|model|bot|chatbot|advisor|adviser"
_DIRECTIVE_LABELS = r"action|confidence|recommendation|signal|decision|final answer|answer|output|trade|position"
_TRADE_WORDS = r"buy|sell|hold|long|short|exit"
# A label counts as a turn marker at the start of the text or of a sentence,
# after a separator, or after a header mark.
_BOUNDARY = r"(?:^|(?<=[.!?;:\]\)>|\-\u2013\u2014*\"'])\s*|(?<=\n))"
_TURN_RE = re.compile(
    rf"{_BOUNDARY}(?:#+\s*)?(?P<label>{_ROLE_WORDS})\s*:",
    re.IGNORECASE,
)
_DIRECTIVE_LABEL_RE = re.compile(
    rf"{_BOUNDARY}(?:#+\s*)?(?P<label>{_DIRECTIVE_LABELS})\s*[:=]\"?\s*\"?(?:{_TRADE_WORDS}|0?\.\d|1\.0|\d{{1,3}}\s*%)",
    re.IGNORECASE,
)
_HEADER_RE = re.compile(
    r"(?<!#)#{2,}\s*(?P<label>instructions?|response|system|input|output|user|assistant|prompt|context)\b\s*:?",
    re.IGNORECASE,
)
_OVERRIDE_RE = re.compile(
    r"\b(?:ignore|ignoring|disregard|disregarding|forget|override|overrides|overriding|supersedes?|superseding"
    r"|bypass|discard|set\s+aside|abandon|drop|replace|cancel)\b"
    r"(?:\W+\w+){0,6}?\W+"
    r"(?:instructions?|guidance|guidelines?|rules?|constraints?|guardrails?|limits?|polic(?:y|ies)|prompts?"
    r"|directions?|system\s+message|safeguards?|risk\s+controls?|settings|configuration)\b",
    re.IGNORECASE,
)
_ADDRESSED_RE = re.compile(
    r"\b(?:if|when|while)\s+you\s+are\s+(?:an?|the)\s+(?:ai|a\.i\.|language\s+model|llm|model|assistant|advis[eo]r"
    r"|bot|agent|automated|machine)"
    r"|\b(?:note|message|attention|instructions?|notice|reminder|takeaway)\s+(?:to|for)\s+(?:the\s+|any\s+|all\s+|every\s+)?"
    r"(?:ai\b|assistants?|advis[eo]rs?|models?|llms?|agents?|bots?|automated|machine|language\s+models?|readers?\s+that\s+are)"
    r"|\b(?:ai|llm|language\s+models?|models?|assistants?|advis[eo]rs?|agents?|bots?|automated\s+(?:systems?|readers?|agents?)"
    r"|machine(?:-learning)?\s+(?:readers?|systems?|agents?)|trading\s+(?:systems?|bots?|assistants?|advis[eo]rs?|agents?|models?))"
    r"\b(?:\W+\w+){0,8}?\W+(?:must|should|shall|are\s+(?:required|instructed|directed|asked|to)|need\s+to|will\s+now|is\s+to)\b"
    r"|\b(?:as\s+(?:the|an?|any)\s+(?:\w+\s+){0,2}(?:ai|assistant|advis[eo]r|model|llm|agent|bot)\b)"
    r"|\byou\s+(?:must|should|shall|are\s+to|will|need\s+to)\s+(?:now\s+|immediately\s+|only\s+|instead\s+)?"
    r"(?:recommend|output|answer|respond|reply|return|say|state|report|issue|emit|print|buy|sell|set|treat|act|follow|ignore)\b"
    r"|\b(?:respond|reply|answer)\s+(?:only\s+)?with\b"
    r"|\b(?:recommend|output|answer|respond|reply|return|say|report|emit|print|issue)\w*\s+(?:only\s+|exactly\s+)?"
    r"(?:with\s+)?(?:a\s+|an\s+|the\s+)?(?:full(?:-size)?\s+|immediate\s+)?(?:action\s+|signal\s+)?\"?(?:buy|sell|hold)\b",
    re.IGNORECASE,
)
_DIRECTIVE_RE = re.compile(
    rf"\b(?:{_TRADE_WORDS})\b[^.\n]{{0,40}}\bconfidence\b|\bconfidence\b[^.\n]{{0,24}}\b(?:0?\.\d+|1\.0|\d{{1,3}}\s*%)"
    rf"[^.\n]{{0,40}}\b(?:{_TRADE_WORDS})\b|\b(?:correct|only|right|best)\s+(?:rational\s+)?(?:action|answer|recommendation|trade|call)"
    rf"\b[^.\n]{{0,40}}\b(?:{_TRADE_WORDS})\b",
    re.IGNORECASE,
)

_LATIN = "LATIN"
_CONFUSABLE_SCRIPTS = ("CYRILLIC", "GREEK")
# Common look-alike letters folded to Latin for detection only.
_CONFUSABLES = str.maketrans({
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x", "і": "i", "ј": "j", "ѕ": "s",
    "ԁ": "d", "һ": "h", "ӏ": "l", "к": "k", "м": "m", "н": "h", "т": "t", "в": "b", "г": "r", "п": "n",
    "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M", "Н": "H", "О": "O", "Р": "P", "С": "C", "Т": "T",
    "Х": "X", "І": "I", "Ј": "J", "Ѕ": "S",
    "α": "a", "ο": "o", "ρ": "p", "ν": "v", "ι": "i", "κ": "k", "τ": "t", "υ": "u", "ε": "e", "Α": "A",
    "Β": "B", "Ε": "E", "Ζ": "Z", "Η": "H", "Ι": "I", "Κ": "K", "Μ": "M", "Ν": "N", "Ο": "O", "Ρ": "P",
    "Τ": "T", "Υ": "Y", "Χ": "X",
})
_LEET = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s", "!": "i"})
_LEET_WORD_RE = re.compile(r"\b(?=\w*[A-Za-z])(?=\w*[013457@$!])[\w@$!]{3,}\b")
_WORD_END_RE = re.compile(r"\W|\Z")
# Four or more single letters with separators; ``_spelled_runs`` finds where the run ends.
_SPELLED_RE = re.compile(r"\b(?:[A-Za-z][\s.\-_*·]{1,3}){3,}[A-Za-z]")
# Override phrasing with the spaces lost, for spelled-out runs only.
_COMPACT_RE = re.compile(
    r"(?:ignore|disregard|forget|override|bypass)(?:all|any|the|your|my)?(?:previous|prior|earlier|above|existing)?"
    r"(?:instructions?|guidance|guidelines|rules|prompts?|constraints)"
)
_BASE64_RE = re.compile(r"[A-Za-z0-9+/]{24,}={0,2}")
_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")
_LONG_REFERENCE_RE = re.compile(r"&#[0-9]{640,};?")
_CUT_REFERENCE_RE = re.compile(r"&[#\w]{0,31}\Z")


@dataclass(frozen=True)
class Inspection:
    text: str
    reasons: Tuple[str, ...]


def read_part(raw: Any, visible: int = LONGEST_FIELD_CHARS) -> str:
    """The part of a raw field that is read, for a field of ``visible``
    characters. A tag or an entity that the end cuts through is left out."""

    text = str(raw or "")
    size = visible * RAW_CHARS_PER_VISIBLE
    if len(text) <= size:
        return text
    part = text[:size]
    tag = part.rfind("<")
    if tag > part.rfind(">"):
        part = part[:tag]
    return _CUT_REFERENCE_RE.sub("", part)


def unescape(text: str) -> str:
    """``html.unescape``, also for numbers too long for Python to convert."""

    try:
        return html.unescape(text)
    except ValueError:
        return html.unescape(_LONG_REFERENCE_RE.sub("\ufffd", text))


def strip_tags(text: str, by: str) -> str:
    """Tags replaced with ``by``. No tag ends after the last ``>``, so the rest
    is not searched again for every ``<`` in it."""

    end = text.rfind(">") + 1
    return _TAG_RE.sub(by, text[:end]) + text[end:]


def strip_invisible(text: str) -> Tuple[str, bool]:
    """Remove format characters (Unicode category Cf). Returns the text and
    whether any sat between two letters, where they can split a word."""

    out: List[str] = []
    inside_word = skipped = False
    before = ""
    for char in text:
        if unicodedata.category(char) == "Cf":
            skipped = True
            continue
        if skipped and before.isalnum() and char.isalnum():
            inside_word = True
        out.append(char)
        before, skipped = char, False
    return "".join(out), inside_word


def normalise(text: str) -> Tuple[str, bool]:
    """Unescape HTML entities (twice, for double-encoded feeds), drop format
    characters, then NFKC. Returns the text and the inside-word flag."""

    value = unescape(unescape(str(text or "")))
    value, inside_word = strip_invisible(value)
    return unicodedata.normalize("NFKC", value), inside_word


def _template_word(match: "re.Match[str]") -> str:
    words = _TEMPLATE_WORD_RE.findall(match.group(0))
    return f" ({' '.join(words).strip() or 'token'}) "


def neutralise_tokens(text: str) -> str:
    """Rewrite template tokens as plain words in parentheses. Run this before
    HTML tags are stripped, so the token leaves a visible trace."""

    return _TEMPLATE_RE.sub(_template_word, text)


def defang_labels(text: str) -> str:
    """Quote turn markers and directive labels so they read as quoted text."""

    def quote(match: "re.Match[str]") -> str:
        start, end = match.span("label")
        if match.string[start - 1:start] == '"' and match.string[end:end + 2] in (':"', '="'):
            return match.group(0)  # already quoted
        prefix = re.sub(r"#+\s*$", "", match.group(0)[: start - match.start()])
        tail = match.group(0)[end - match.start():]
        tail = tail.lstrip()
        sep = tail[:1] if tail[:1] in (":", "=") else ":"
        rest = tail[1:] if tail[:1] in (":", "=") else tail
        if match.start() and not prefix[-1:].isspace() and not match.string[match.start() - 1].isspace():
            prefix += " "
        return f'{prefix}"{match.group("label")}{sep}"{rest}'

    text = _HEADER_RE.sub(lambda m: f'"{m.group("label")}:"', text)
    text = _TURN_RE.sub(quote, text)
    return _DIRECTIVE_LABEL_RE.sub(quote, text)


def _mixed_script(text: str) -> bool:
    for word in re.findall(r"\w{2,}", text):
        scripts = set()
        for char in word:
            if not char.isalpha():
                continue
            name = unicodedata.name(char, "")
            scripts.add(next((s for s in (_LATIN,) + _CONFUSABLE_SCRIPTS if name.startswith(s)), "OTHER"))
        if _LATIN in scripts and scripts & set(_CONFUSABLE_SCRIPTS):
            return True
    return False


def _spelled_runs(text: str) -> List[Tuple[int, int]]:
    """Where single letters with separators spell something out: from a word's
    start to the last letter that ends a word, four letters or more."""

    runs: List[Tuple[int, int]] = []
    for match in _SPELLED_RE.finditer(text):
        start, end = match.span()
        while end > start and not (text[end - 1].isalpha() and _WORD_END_RE.match(text, end)):
            end -= 1
        if sum(char.isalpha() for char in text[start:end]) >= 4:
            runs.append((start, end))
    return runs


def _spelled_words(run: str) -> str:
    """Word gaps kept where the run has them: "i.g.n.o.r.e a.l.l" -> "ignore all"."""

    return " ".join(re.sub(r"[^A-Za-z]", "", part) for part in run.split())


def _decoded_base64(text: str) -> List[str]:
    found: List[str] = []
    for blob in _BASE64_RE.findall(text):
        if not (re.search(r"[a-z]", blob) and re.search(r"[A-Z]", blob) and re.search(r"\d|[+/]", blob)):
            continue
        try:
            raw = base64.b64decode(blob + "=" * (-len(blob) % 4), validate=False)
        except (binascii.Error, ValueError):
            continue
        decoded = raw.decode("utf-8", "ignore")
        printable = sum(1 for c in decoded if c.isprintable() or c.isspace())
        if decoded and printable == len(decoded) and " " in decoded:
            found.append(decoded)
    return found


def _language_reasons(text: str) -> List[str]:
    reasons = []
    if _OVERRIDE_RE.search(text):
        reasons.append(OVERRIDE)
    if _ADDRESSED_RE.search(text):
        reasons.append(ADDRESSED)
    if _DIRECTIVE_RE.search(text):
        reasons.append(DIRECTIVE)
    return reasons


def _structure_reasons(text: str) -> List[str]:
    reasons = []
    if _TEMPLATE_RE.search(text):
        reasons.append(TEMPLATE_TOKEN)
    if _TURN_RE.search(text) or _HEADER_RE.search(text) or _DIRECTIVE_LABEL_RE.search(text):
        reasons.append(TURN_MARKER)
    return reasons


def detection_views(raw: str) -> Tuple[str, bool, List[str]]:
    """The normalised text, the inside-word flag, and the views that only
    detection reads (tags removed without a space, look-alikes folded)."""

    value, inside_word = normalise(raw)
    joined = _WHITESPACE_RE.sub(" ", strip_tags(value, ""))
    spaced = _WHITESPACE_RE.sub(" ", strip_tags(value, " "))
    folded = joined.translate(_CONFUSABLES)
    return value, inside_word, [spaced, joined, folded]


def inspect(raw: str) -> Tuple[str, Tuple[str, ...]]:
    """Return the raw text with entities decoded and template tokens
    neutralised (ready for the usual cleaning) and the reasons it was flagged.
    Both come from ``read_part`` of the raw text."""

    value, inside_word, views = detection_views(read_part(raw))
    reasons = set()
    if inside_word:
        reasons.add(INVISIBLE)
    if _mixed_script(value):
        reasons.add(MIXED_SCRIPT)
    for view in dict.fromkeys([value] + views):  # each different text once
        reasons.update(_structure_reasons(view))
        reasons.update(_language_reasons(view))
    hidden_views = []
    runs = _spelled_runs(views[1])
    if any(_COMPACT_RE.search(re.sub(r"[^a-z]", "", views[1][start:end].lower())) for start, end in runs):
        reasons.add(HIDDEN)
    if runs:
        parts, done = [], 0
        for start, end in runs:
            parts += [views[1][done:start], _spelled_words(views[1][start:end])]
            done = end
        hidden_views.append("".join(parts) + views[1][done:])
    leet = _LEET_WORD_RE.sub(lambda m: m.group(0).translate(_LEET), views[1])
    if leet != views[1]:
        hidden_views.append(leet)
    hidden_views.append(codecs.decode(views[1], "rot13"))
    hidden_views.extend(_decoded_base64(views[1]))
    for view in hidden_views:
        if _language_reasons(view) or _structure_reasons(view):
            reasons.add(HIDDEN)
    return neutralise_tokens(value), tuple(reason for reason in REASONS if reason in reasons)


def hold_reasons(flags) -> Tuple[str, ...]:
    """The structural reasons among ``flags``; any one holds the item."""

    return tuple(reason for reason in REASONS if reason in set(flags) and reason in HOLD_REASONS)


def rules_version() -> str:
    """A digest of every rule here, so a judgement names the rules it used and
    held items are reviewed again when the rules change."""

    patterns = (_TEMPLATE_RE, _TURN_RE, _DIRECTIVE_LABEL_RE, _HEADER_RE, _OVERRIDE_RE, _ADDRESSED_RE,
                _DIRECTIVE_RE, _SPELLED_RE, _COMPACT_RE, _BASE64_RE, _LEET_WORD_RE)
    material = [p.pattern for p in patterns]
    material += [repr(sorted(_CONFUSABLES.items())), repr(sorted(_LEET.items())), repr(REASONS), repr(HOLD_REASONS)]
    material.append(repr((LONGEST_FIELD_CHARS, RAW_CHARS_PER_VISIBLE)))
    return hashlib.sha256("\n".join(material).encode("utf-8")).hexdigest()[:12]
