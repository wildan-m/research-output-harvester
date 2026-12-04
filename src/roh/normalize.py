"""Normalisation shared by every source: DOIs, titles, names and language codes.

Titles are compared across sources and across scripts, so the folding is script-aware:
accents are removed from Latin, Greek and Cyrillic letters only (a Japanese voicing mark
changes the word, an acute accent on a Latin vowel usually does not), and runs of Han and
kana characters, which carry no spaces between words, are split into character bigrams so
that blocking and token overlap work for Chinese and Japanese titles as well.
"""

from __future__ import annotations

import hashlib
import html
import json
import re
import unicodedata
from collections.abc import Iterable, Mapping
from urllib.parse import unquote

_DOI_PREFIX = re.compile(
    r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*|info:doi/|urn:doi:)", re.IGNORECASE
)
_DOI_SHAPE = re.compile(r"^10\.\d{4,9}/\S+$")
_DOI_IN_TEXT = re.compile(r"10\.\d{4,9}/[^\s\"']+")
_CLOSERS = {")": "(", "]": "[", ">": "<"}
# Inline formatting (italics, sub- and superscripts, JATS and MathML variants) is removed
# without a trace so "Perowskit</i>-Solarzellen" stays one word; any other tag is a break.
_INLINE_MARKUP = re.compile(
    r"</?(?:[a-z]+:)?(?:i|b|u|em|strong|sup|sub|sc|scp|italic|bold|underline|span|font|small)"
    r"(?:\s[^<>]{0,300})?/?>",
    re.IGNORECASE,
)
_MARKUP = re.compile(r"<[^<>]{0,300}>")
_SPACES = re.compile(r"\s+")

# Latin letters that do not decompose into a base letter plus a combining mark.
_LETTERS = str.maketrans(
    {"ø": "o", "đ": "d", "ł": "l", "æ": "ae", "œ": "oe", "þ": "th", "ð": "d", "ı": "i", "ħ": "h"}
)

# Short words that say nothing about which work a title belongs to. Used for blocking only:
# the similarity scores still see every token.
STOPWORDS = frozenset(
    """
    a an and are as at by for from in into is of on or the to using via with de del der des di
    die du el en et für im la le les los por sur und van von y zu и в во на с со по для о об от
    к из
    """.split()
)

_NAME_SUFFIXES = frozenset({"jr", "sr", "ii", "iii", "iv"})

_LANGUAGE_CODES = {
    "eng": "en",
    "jpn": "ja",
    "rus": "ru",
    "deu": "de",
    "ger": "de",
    "fra": "fr",
    "fre": "fr",
    "spa": "es",
    "zho": "zh",
    "chi": "zh",
    "kor": "ko",
    "por": "pt",
    "ita": "it",
    "slv": "sl",
    "pol": "pl",
    "ces": "cs",
    "cze": "cs",
    "ukr": "uk",
    "nld": "nl",
    "dut": "nl",
    "swe": "sv",
}


def normalize_doi(value: str | None) -> str | None:
    """Canonical lower-case DOI (``10.xxxx/...``) from a DOI field, or None when it is not one.

    Accepts the forms sources use: bare, ``https://doi.org/``, ``doi:``, ``info:doi/`` and
    URL-encoded slashes. DOIs are case-insensitive, so the canonical form is lower case.
    """
    if not value:
        return None
    text = _DOI_PREFIX.sub("", unquote(value.strip())).strip()
    text = text.lower()
    return text if _DOI_SHAPE.match(text) else None


def find_doi(text: str | None) -> str | None:
    """First DOI inside free text, such as an oai_dc identifier or relation value."""
    if not text:
        return None
    match = _DOI_IN_TEXT.search(unquote(text))
    if not match:
        return None
    doi = match.group(0).rstrip(".,;:")
    # A closing bracket at the end belongs to the DOI only when the DOI opens one too: SICI
    # DOIs such as 10.1002/(SICI)...<417::AID-JBM2>3.0.CO;2-H are bracketed on purpose.
    while doi and doi[-1] in _CLOSERS and doi.count(_CLOSERS[doi[-1]]) < doi.count(doi[-1]):
        doi = doi[:-1].rstrip(".,;:")
    return normalize_doi(doi)


def strip_markup(text: str | None) -> str:
    """Removes markup (Crossref titles carry HTML, JATS and MathML tags) and HTML entities,
    and collapses the whitespace left behind."""
    if not text:
        return ""
    text = _MARKUP.sub(" ", _INLINE_MARKUP.sub("", text))
    return _SPACES.sub(" ", html.unescape(text)).strip()


def _is_cjk(code_point: int) -> bool:
    return (
        0x4E00 <= code_point <= 0x9FFF  # CJK unified ideographs
        or 0x3400 <= code_point <= 0x4DBF  # extension A
        or 0x20000 <= code_point <= 0x2A6DF  # extension B
        or 0xF900 <= code_point <= 0xFAFF  # compatibility ideographs
        or 0x3040 <= code_point <= 0x30FF  # hiragana and katakana
        or 0x31F0 <= code_point <= 0x31FF  # katakana phonetic extensions
    )


def _strip_accents(text: str) -> str:
    kept: list[str] = []
    base = 0
    for char in unicodedata.normalize("NFD", text):
        if unicodedata.category(char) == "Mn":
            # Drop the mark only when it sits on a Latin, Greek or Cyrillic letter.
            if base < 0x0530 or 0x1E00 <= base <= 0x1FFF:
                continue
        else:
            base = ord(char)
        kept.append(char)
    return unicodedata.normalize("NFC", "".join(kept))


def fold(text: str | None) -> str:
    """Comparison form of a string: markup removed, NFKC, case-folded, accents removed,
    punctuation and symbols turned into single spaces."""
    if not text:
        return ""
    text = unicodedata.normalize("NFKC", strip_markup(text)).casefold().translate(_LETTERS)
    text = _strip_accents(text)
    chars = [" " if unicodedata.category(char)[0] in "PSZC" else char for char in text]
    return _SPACES.sub(" ", "".join(chars)).strip()


def title_key(title: str | None) -> str | None:
    """Folded title, or None when nothing is left."""
    return fold(title) or None


def _bigrams(chars: list[str]) -> list[str]:
    if len(chars) == 1:
        return chars
    return [chars[i] + chars[i + 1] for i in range(len(chars) - 1)]


def tokens(key: str | None) -> list[str]:
    """Distinct tokens of a folded string, in order of first appearance.

    Words are split on spaces; inside a word, every run of Han or kana characters becomes
    character bigrams (a lone character stays as it is).
    """
    if not key:
        return []
    out: list[str] = []
    for word in key.split(" "):
        run: list[str] = []
        other: list[str] = []
        for char in word:
            if _is_cjk(ord(char)):
                if other:
                    out.append("".join(other))
                    other = []
                run.append(char)
            else:
                if run:
                    out.extend(_bigrams(run))
                    run = []
                other.append(char)
        if other:
            out.append("".join(other))
        if run:
            out.extend(_bigrams(run))
    return list(dict.fromkeys(out))


def blocking_tokens(title_tokens: Iterable[str], limit: int = 3) -> list[str]:
    """The tokens a record is blocked on: its longest informative tokens.

    Long words are rare across the corpus, so they make small blocks; using three of them
    means a typo in one word does not stop two copies of a title from meeting.
    """
    usable = []
    for token in title_tokens:
        if token in STOPWORDS or token.isdigit():
            continue
        cjk = _is_cjk(ord(token[0]))
        if not cjk and len(token) < 4:
            continue
        usable.append(token)
    usable.sort(key=lambda token: (-len(token), token))
    return usable[:limit]


def surname_key(name: str | None) -> str | None:
    """Folded family name from a display name.

    Handles "Family, Given", "Given Family", generational suffixes ("Jr", "III") and
    numbered names such as "Test Author 7". A name written without spaces (common for
    Chinese and Japanese names) is kept whole.
    """
    if not name or not name.strip():
        return None
    if "," in name:
        return fold(name.split(",", 1)[0]) or None
    parts = fold(name).split()
    if not parts:
        return None
    while len(parts) > 1 and parts[-1] in _NAME_SUFFIXES:
        parts.pop()
    if len(parts) > 1 and parts[-1].isdigit():
        return " ".join(parts[-2:])
    return parts[-1]


def language_code(value: str | None) -> str | None:
    """ISO 639-1 code from the forms sources use ("en", "en-GB", "eng", "jpn")."""
    if not value or not value.strip():
        return None
    head = value.strip().lower().replace("_", "-").split("-")[0]
    if len(head) == 2 and head.isalpha():
        return head
    return _LANGUAGE_CODES.get(head)


def ror_id(value: str | None) -> str | None:
    """The bare nine-character ROR id from ``https://ror.org/...`` or a bare id."""
    if not value:
        return None
    text = value.strip().lower().rstrip("/")
    return text.rsplit("/", 1)[-1] or None


def openalex_id(value: str | None) -> str | None:
    """Short OpenAlex id (``W123``, ``I123``) from its URL form."""
    if not value:
        return None
    text = value.strip().rstrip("/")
    return text.rsplit("/", 1)[-1].upper() or None


def content_hash(fields: Mapping[str, object]) -> str:
    """Stable SHA-256 of a mapping, independent of key order."""
    payload = json.dumps(fields, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
