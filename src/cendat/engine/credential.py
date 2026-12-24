"""The API key, the redaction of text against it, the check of a reply for
it, and the token that cancels a run or a blocking call.

A :class:`Credential` holds the key. It accepts 32 to 128 ASCII letters and
digits and refuses anything else when it is made: a Census key is 40
hexadecimal characters, and no code, name or identifier the API uses is that
long and that shape, so a key can never be mistaken for data (a shorter
value could equal an ordinary identifier such as a tract's ``GEO_ID``). It
prevents
*accidental* disclosure: its ``repr`` and ``str`` are redacted; it cannot be
pickled, copied, re-initialised or turned into JSON; and no attribute, slot,
state hook or the default object protocol hands out the value. Only
:meth:`Credential.reveal`, which the transport calls when it builds a
request, returns it. It is not a boundary against code running in the same
process, which can always call ``reveal()``; an injected transport is inside
the trusted boundary.

A :class:`Redactor` holds the credentials in use and rewrites text against
all of them before the library logs or stores it. :func:`redact_record` is
the one place that rewrites a whole record (an issue, a failure, an event,
anything nested in them): every text field, at any depth, mapping keys
included.

:func:`reply_echoes` is the one check of a reply for a key (see its
docstring for exactly what it finds, and what it does not). Redaction and
:meth:`Credential.occurs_in` use the same recognition: a text is redacted
exactly when the check would find a key in it. A key written plainly or
in one layer of encoding is cut out (``[redacted]``); a text in which a key
is found only after decoding is replaced whole (:data:`WITHHELD`).

**What this module keeps of a key.** Per live :class:`Credential`, one
entry in a private registry: the key, the key in lower case and the
compiled pattern that finds it in one layer of encoding. The entry is
dropped when the credential object is collected (it is held by weak
reference), and nothing else here keeps the key or anything built from
it: the pattern is compiled outside the regular-expression module's
cache, recognition keeps nothing between calls, and a :class:`Redactor`
holds credential objects only while they are held.

**What is not covered.** The checks and the redaction look for the keys
held *when* a reply arrives or a record is published or stored. A key set
after a query was run is not looked for in what was already stored: a
result, an archive, a saved query or an export written earlier, or a plan
returned earlier, is not rewritten. (A query that holds a key the engine
holds is refused before it runs; the app checks what it saves.) Text a
caller supplies and keeps is the caller's.

A :class:`CancelToken` is a flag that any thread may set once. Waiting code
blocks on it with :meth:`CancelToken.wait`; code that waits on something else
registers a callback with :meth:`CancelToken.on_cancel`.
"""

from __future__ import annotations

import dataclasses
import enum
import hashlib
import hmac
import html
import re
import threading
import types
import weakref
from collections.abc import Mapping
from typing import Any, Callable, Iterable, Optional
from urllib.parse import unquote

from cendat.contracts import CredentialError, Issue
from cendat.contracts.transport import MAX_KEY_LENGTH, MIN_KEY_LENGTH

from .permit import step as permit_step

_KEY_RE = re.compile(r"[A-Za-z0-9]{%d,%d}" % (MIN_KEY_LENGTH, MAX_KEY_LENGTH))
REDACTED = "[redacted]"


class _Secret:
    """What a credential holds, kept outside the credential object itself:
    the key, the key in lower case, and the pattern that finds it written in
    a single layer of encoding (:func:`_matcher`)."""

    __slots__ = ("key", "lower", "pattern")

    def __init__(self, key: str) -> None:
        self.key = key
        self.lower = key.lower()
        self.pattern = _matcher(key)


# The values live here, keyed by the credential object, so that nothing
# reachable from the object (slots, state, reduction) carries them. The
# entry, and with it the key and its pattern, goes when the credential
# object is collected; nothing else in this module keeps either (the
# pattern is compiled outside the regular-expression module's cache, see
# :func:`_compile_private`).
_SECRETS: "weakref.WeakKeyDictionary[Credential, _Secret]" = weakref.WeakKeyDictionary()
_SECRETS_LOCK = threading.Lock()


def _compile_private(source: str, flags: int) -> "re.Pattern[str]":
    """``source`` compiled without entering the regular-expression module's
    cache, which would otherwise keep a pattern made from a key (and so the
    key) alive after the credential is gone. ``re.compile`` is
    ``re._compiler.compile`` plus that cache on every supported Python;
    where the compiler is not found, the pattern is compiled through
    ``re.compile`` and the cache is emptied."""
    compiler = getattr(getattr(re, "_compiler", None), "compile", None)
    if compiler is not None:
        return compiler(source, flags)
    pattern = re.compile(source, flags)  # pragma: no cover - other interpreters
    re.purge()  # pragma: no cover
    return pattern  # pragma: no cover


def _char_forms(ch: str) -> str:
    """Every way one character of a key is written in a single layer, as one
    pattern: plainly (any letter case), percent-encoded, as a JSON
    ``\\u00XX`` escape, or as an HTML decimal or hexadecimal reference (any
    number of leading zeros, the semicolon optional), for either letter
    case."""
    codes = sorted({ord(ch.lower()), ord(ch.upper())})
    hexa = "|".join(f"{c:02x}" for c in codes)
    return (f"(?:{re.escape(ch)}|%(?:{hexa})|\\\\u00(?:{hexa})"
            f"|&\\#(?:0*(?:{'|'.join(str(c) for c in codes)})|x0*(?:{'|'.join(f'{c:x}' for c in codes)}));?)")


def _matcher(key: str) -> "re.Pattern[str]":
    """A pattern matching ``key`` in any letter case with each character
    written in any of its :func:`_char_forms`, in any mix: the key under one
    layer of encoding that may differ from character to character. It is
    matched at every position, so text before the key never changes what
    is found. Its cost is linear in the text searched (at most the key's
    length of steps per position)."""
    return _compile_private("".join(_char_forms(ch) for ch in key), re.IGNORECASE)


def _text_of(data: Any) -> Optional[str]:
    if isinstance(data, str):
        return data
    if isinstance(data, (bytes, bytearray, memoryview)):
        return bytes(data).decode("latin-1")
    return None


class Credential:
    """An API key: 32 to 128 ASCII letters and digits.

    Anything else raises :class:`~cendat.contracts.CredentialError` with the
    code ``credential.invalid`` at once; the message never repeats the value.

    It prevents accidental disclosure (printing, logging, pickling, copying,
    serialising, attribute traversal); it is not a boundary against code in
    the same process. Equality is identity: two credentials holding the same
    key are told apart by :meth:`same_as`, which compares values in constant
    time without revealing them.
    """

    __slots__ = ("__weakref__",)

    def __init_subclass__(cls, **kwargs: Any) -> None:
        raise TypeError("Credential cannot be subclassed")

    def __init__(self, key: str) -> None:
        if not isinstance(key, str) or _KEY_RE.fullmatch(key) is None:
            raise CredentialError(
                Issue(
                    code="credential.invalid",
                    message=f"An API key is {MIN_KEY_LENGTH} to {MAX_KEY_LENGTH} letters and digits.",
                    field="key",
                )
            )
        with _SECRETS_LOCK:
            if self in _SECRETS:
                raise TypeError("a Credential cannot be re-initialised")
            _SECRETS[self] = _Secret(key)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("a Credential is immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("a Credential is immutable")

    def __repr__(self) -> str:
        return f"Credential({REDACTED})"

    __str__ = __repr__

    def __format__(self, spec: str) -> str:
        return repr(self)

    def __reduce__(self) -> Any:
        raise TypeError("a Credential cannot be pickled")

    def __reduce_ex__(self, protocol: Any) -> Any:
        raise TypeError("a Credential cannot be pickled")

    def __copy__(self) -> Any:
        raise TypeError("a Credential cannot be copied")

    def __deepcopy__(self, memo: Any) -> Any:
        raise TypeError("a Credential cannot be copied")

    def __getstate__(self) -> Any:
        raise TypeError("a Credential cannot be pickled")

    def __setstate__(self, state: Any) -> None:
        raise TypeError("a Credential cannot be unpickled")

    def __eq__(self, other: object) -> bool:
        return self is other

    def __hash__(self) -> int:
        return id(self)

    def _secret(self) -> _Secret:
        secret = _SECRETS.get(self)
        if secret is None:
            raise TypeError("this Credential was never initialised")
        return secret

    def reveal(self) -> str:
        """The key itself. For the transport only, when it builds a request."""
        return self._secret().key

    @property
    def length(self) -> int:
        """How many characters the key has: what a planner needs to size a
        URL (:class:`~cendat.contracts.planning.PlanningInputs`), never the
        key."""
        return len(self._secret().key)

    def same_as(self, other: Any) -> bool:
        """Whether ``other`` is a credential holding the same key. The values
        are compared in constant time and never returned."""
        if not isinstance(other, Credential):
            return False
        return hmac.compare_digest(self._secret().key.encode("ascii"), other._secret().key.encode("ascii"))

    def fingerprint(self, salt: bytes) -> bytes:
        """A keyed digest of the key (HMAC-SHA256 under ``salt``): lets an
        engine recognise the same key later without keeping it. Compare
        fingerprints with :func:`hmac.compare_digest`."""
        if not isinstance(salt, (bytes, bytearray)) or len(salt) < 16:
            raise ValueError("a fingerprint salt is at least 16 bytes")
        return hmac.new(bytes(salt), self._secret().key.encode("ascii"), hashlib.sha256).digest()

    def occurs_in(self, data: Any) -> bool:
        """Whether the key is in ``data`` (text, or bytes read as Latin-1),
        by the one recognition :func:`reply_echoes` makes: in any letter
        case, each character plain or one escape, under up to
        :data:`ECHO_ROUNDS` layers of percent-encoding, HTML character
        references and JSON escapes."""
        text = _text_of(data)
        if text is None:
            return False
        secret = self._secret()
        return _long_text(text, [secret], _overlap(len(secret.key)))

    def redact(self, text: Any) -> Any:
        """``text`` with the key removed (:func:`_redact_text`): each
        occurrence written plainly or in one layer replaced by
        ``[redacted]``; a text in which the key is still found after that
        (it was under more layers) replaced whole by :data:`WITHHELD`.
        Anything that is not text is returned unchanged."""
        if not isinstance(text, str):
            return text
        return _redact_text(text, [self._secret()])


class Redactor:
    """The credentials in use, and text redacted against every one of them.

    :meth:`hold` adds a credential and returns the function that removes it
    again (holds are counted, so the same credential may be held by several
    runs). Safe to use from any thread.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._held: dict = {}  # id(credential) -> [credential, count]

    def hold(self, credential: Optional[Credential]) -> Callable[[], None]:
        if credential is None:
            return lambda: None
        if not isinstance(credential, Credential):
            raise TypeError("a Redactor holds Credential values")
        with self._lock:
            entry = self._held.setdefault(id(credential), [credential, 0])
            entry[1] += 1
        done = []

        def release() -> None:
            if done:
                return
            done.append(True)
            with self._lock:
                entry = self._held.get(id(credential))
                if entry is not None and entry[0] is credential:
                    entry[1] -= 1
                    if entry[1] <= 0:
                        del self._held[id(credential)]

        return release

    def clear(self) -> None:
        """Forget every credential."""
        with self._lock:
            self._held.clear()

    @property
    def count(self) -> int:
        """How many distinct credential objects are held."""
        with self._lock:
            return len(self._held)

    def _credentials(self) -> list:
        with self._lock:
            return [entry[0] for entry in self._held.values()]

    def _secrets(self) -> list:
        return [c._secret() for c in self._credentials()]

    def credentials(self) -> tuple:
        """Every credential held now: what a reply is checked against
        (:func:`reply_echoes`) and what text is redacted against."""
        return tuple(self._credentials())

    def redact(self, text: Any) -> Any:
        """``text`` redacted against every credential held
        (:func:`_redact_text`: a key in plain or one-layer form is replaced
        by ``[redacted]``; a text in which a key is found only after
        decoding is replaced whole by :data:`WITHHELD`)."""
        if not isinstance(text, str):
            return text
        secrets = self._secrets()
        return _redact_text(text, secrets) if secrets else text

    def snapshot(self) -> Optional[Callable[[Any], Any]]:
        """The redaction against the credentials held now, fixed: a function
        that redacts a text as :meth:`redact` does, against exactly those
        credentials, whatever is held or released after it was taken (None
        when none is held). One snapshot serves one whole log record, so a
        hold that ends while the record is formatted changes nothing."""
        secrets = tuple(self._secrets())
        if not secrets:
            return None

        def redact(text: Any) -> Any:
            return _redact_text(text, secrets) if isinstance(text, str) else text

        return redact

    def occurs_in(self, data: Any) -> bool:
        """Whether any credential held is in ``data``, by the recognition
        :meth:`Credential.occurs_in` makes."""
        return any(c.occurs_in(data) for c in self._credentials())

    def echoed(self, *, body: Any = None, parsed: Any = None, headers: Any = None) -> bool:
        """Whether a reply holds any credential held now, by
        :func:`reply_echoes`."""
        return reply_echoes(self._credentials(), body=body, parsed=parsed, headers=headers)

    def redact_record(self, value: Any) -> Any:
        """``value`` with every text field redacted, at any depth
        (:func:`redact_record`)."""
        return redact_record(value, self.redact)

    def redact_issue(self, issue: Issue) -> Issue:
        """``issue`` with every text field redacted (:func:`redact_record`):
        message, value, path, product and level alike."""
        return redact_record(issue, self.redact)


# --------------------------------------------------------------------------
# A reply that repeats a key
# --------------------------------------------------------------------------

#: How many encodings, one after another, recognition undoes at most; so
#: the key under up to this many layers of encoding is found (see
#: :func:`reply_echoes`).
ECHO_ROUNDS = 3
#: What replaces a whole text in which a key is found only after decoding,
#: where the key's exact place cannot be cut out.
WITHHELD = "[text withheld]"

_JSON_ESCAPE_RE = re.compile(r'\\(?:u([0-9A-Fa-f]{4})|(["\\/bfnrt]))')
_JSON_SIMPLE = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
_BOM_UTF8 = b"\xef\xbb\xbf"
#: HTML character references, as :func:`html.unescape` reads them.
_CHARREF_RE = re.compile(r"&(#[0-9]+;?|#[xX][0-9a-fA-F]+;?|[^\t\n\f <&#;]{1,32};?)")
#: More significant digits than any code point has, in either base.
_CHARREF_DIGITS = 8


def _json_unescape(text: str) -> str:
    def one(m: "re.Match[str]") -> str:
        if m.group(1) is not None:
            return chr(int(m.group(1), 16))
        return _JSON_SIMPLE[m.group(2)]

    return _JSON_ESCAPE_RE.sub(one, text)


def _percent_decode(text: str) -> str:
    """Percent-encoding undone as UTF-8; a malformed or partial escape (``%``,
    ``%4``, ``%zz``) stays as it is, and bytes that are not UTF-8 become
    U+FFFD. Never raises."""
    return unquote(text, encoding="utf-8", errors="replace")


def _charref(m: "re.Match[str]") -> str:
    body = m.group(1)
    if body[0] != "#":
        return html.unescape(m.group(0))  # a named reference: short by the pattern
    hexadecimal = body[1] in "xX"
    digits = body[2 if hexadecimal else 1:].rstrip(";").lstrip("0") or "0"
    if len(digits) > _CHARREF_DIGITS:
        return "\ufffd"  # beyond any code point: what html.unescape gives for one
    return html.unescape(("&#x" if hexadecimal else "&#") + digits + ";")


#: A decimal reference that might meet the interpreter's limit on the
#: digits of an integer it converts from text (4300 by default, never set
#: below 640; hexadecimal is not limited).
_LONG_DECIMAL_REF_RE = re.compile(r"&#[0-9]{600}")


def _html_decode(text: str) -> str:
    """HTML character references undone exactly as :func:`html.unescape`
    undoes them, but for a reference of any length: where a decimal
    reference has 600 digits or more, each reference is read by its
    significant digits, never raising for the interpreter's limit on
    integer digits."""
    if _LONG_DECIMAL_REF_RE.search(text) is None:
        return html.unescape(text)
    return _CHARREF_RE.sub(_charref, text)


#: The decoders recognition applies, each with what a text must hold for
#: it to change anything: a decoder is applied only where that is found.
_UNDO = (
    (re.compile(r"%[0-9A-Fa-f]{2}"), _percent_decode),
    (re.compile(r"&[#A-Za-z]"), _html_decode),
    (re.compile(r'\\[u"\\/bfnrt]'), _json_unescape),
)


#: How many characters one encoding layer may turn one character into, at
#: most, for a key to be found across a window edge: the longest accepted
#: form of a letter or digit is six (``&#122;``, ``&#x7a;``, ``\u007a``),
#: and two more allow for leading zeros in a character reference.
ECHO_EXPANSION = 8
#: The size of the windows a long body or text is scanned in, in bytes or
#: characters (made larger when a key's longest form needs it).
ECHO_WINDOW = 1024 * 1024


def _overlap(longest_key: int) -> int:
    """Characters a window must share with the next so that a key in its
    most expanded promised form (:data:`ECHO_ROUNDS` layers in all, each
    at most :data:`ECHO_EXPANSION` characters for one), written in UTF-16,
    lies whole inside one window. Considering every decoding instead of one
    sequence does not change it: each candidate is the window's own text
    under at most :data:`ECHO_ROUNDS` decoders, so a form that lies whole in
    a window is found in it."""
    return 2 * longest_key * ECHO_EXPANSION ** ECHO_ROUNDS


def _window(overlap: int) -> int:
    window = max(ECHO_WINDOW, 4 * overlap)
    return window + (window % 2)


def _windows(length: int, window: int, overlap: int) -> Iterable:
    """``(start, stop)`` of windows covering ``range(length)``, each sharing
    ``overlap`` with the next; every stretch of ``overlap`` lies whole in
    one of them. Starts are even, for UTF-16."""
    step = window - overlap
    step -= step % 2
    start = 0
    while True:
        yield start, min(length, start + window)
        permit_step()
        if start + window >= length:
            return
        start += step


def _body_texts(raw: Any, secrets: list, overlap: int) -> bool:
    """Whether a key is in a raw body, read in windows: as UTF-8, or UTF-16
    when the body begins with a byte-order mark, and with every NUL byte
    removed. One window's texts at a time."""
    view = memoryview(raw).cast("B") if not isinstance(raw, (bytes, bytearray)) else raw
    length = len(view)
    head = bytes(view[:3])
    codec, first = "utf-8", 0
    if head[:2] == b"\xff\xfe":
        codec, first = "utf-16-le", 2
    elif head[:2] == b"\xfe\xff":
        codec, first = "utf-16-be", 2
    elif head == _BOM_UTF8:
        first = 3
    window = _window(overlap)
    for start, stop in _windows(length - first, window, overlap):
        chunk = bytes(view[first + start:first + stop])
        if _found(chunk.decode(codec, errors="replace"), secrets):
            return True
        if b"\x00" in chunk and _found(chunk.replace(b"\x00", b"").decode("utf-8", errors="replace"), secrets):
            return True
        del chunk
    return False


def _long_text(text: str, secrets: list, overlap: int) -> bool:
    window = _window(overlap)
    return any(_found(text[start:stop], secrets) for start, stop in _windows(len(text), window, overlap))


def _texts(value: Any) -> Iterable:
    """Every text in a parsed value, mapping keys included, at any depth,
    one at a time (bytes are read as a body)."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, (str, bytes, bytearray, memoryview)):
            yield item
        elif isinstance(item, Mapping):
            for k, v in item.items():
                stack.append(k)
                stack.append(v)
        elif isinstance(item, (list, tuple, set, frozenset)):
            stack.extend(item)


def _parsed_texts(texts: Iterable, secrets: list, overlap: int) -> bool:
    """Whether a key is in any of ``texts``. Short texts are scanned
    together, a window's worth at a time (joined by NUL, which no key
    holds); a long one is scanned in windows of its own."""
    window = _window(overlap)
    batch: list = []
    size = 0
    for text in texts:
        if not isinstance(text, str):
            if _body_texts(text, secrets, overlap):
                return True
            continue
        if len(text) > window:
            if _long_text(text, secrets, overlap):
                return True
            continue
        batch.append(text)
        size += len(text) + 1
        if size >= window:
            if _found("\x00".join(batch), secrets):
                return True
            batch, size = [], 0
            permit_step()
    return bool(batch) and _found("\x00".join(batch), secrets)


def _matches(text: str, secrets: list, escapes: bool = True) -> bool:
    """Whether any key is in ``text``: with each character plain or one
    escape (:func:`_matcher`) when ``escapes``, else plainly. A text without
    ``%``, ``&`` or ``\\`` holds no escape, and is searched for the key
    itself."""
    if escapes and ("%" in text or "&" in text or "\\" in text):
        return any(s.pattern.search(text) is not None for s in secrets)
    lower = text.lower()
    return any(s.lower in lower for s in secrets)


def _digest(text: str) -> bytes:
    return hashlib.blake2b(text.encode("utf-8", "surrogatepass"), digest_size=16).digest()


#: The characters every form of a key inside the boundary is made of:
#: letters and digits, and those of the escapes (``%XX``, ``&#NN;``,
#: ``&#xNN;``, ``&name;``, ``\\u00XX``, ``\\\\``). Each layer writes each
#: character it encodes with these alone, so a key under up to three layers
#: lies inside one unbroken run of them, at least as long as the key.
_KEY_FORM_RUN = re.compile(r"(?<![A-Za-z0-9%&#;\\])[A-Za-z0-9%&#;\\]{" + str(MIN_KEY_LENGTH) + ",}")


#: The same characters as a byte table: 1 for each, 0 for any other byte
#: (every byte of a character outside ASCII is 0).
_KEY_FORM_BYTES = bytes(1 if chr(b) in "%&#;\\" or chr(b).isascii() and chr(b).isalnum() else 0 for b in range(256))


#: How much of a text :func:`_has_run` marks at a time.
_RUN_SLICE = 64 * 1024


def _has_run(text: str, length: int) -> bool:
    """Whether ``text`` holds a run of :data:`_KEY_FORM_RUN` characters at
    least ``length`` long: each slice of :data:`_RUN_SLICE` characters
    (sharing ``length`` with the next, so every run of that length begins
    whole in one) is marked byte by byte and searched for ``length`` marks
    in a row."""
    want = b"\x01" * length
    for start in range(0, max(1, len(text)), _RUN_SLICE):
        piece = text[start:start + _RUN_SLICE + length].encode("utf-8", "surrogatepass")
        if want in piece.translate(_KEY_FORM_BYTES):
            return True
    return False


def _found(text: str, secrets: list) -> bool:
    """Whether any key is in ``text`` (:func:`_search`), looking only where
    one could be: in each unbroken run of the characters of
    :data:`_KEY_FORM_RUN` at least as long as the shortest key. Anything
    else (a space, a quote, a comma, a letter outside ASCII) ends a run and
    belongs to no form of a key, and no escape spans it, so every decoder
    gives the same within a run as within the whole text. An ordinary
    reply, made of names and codes, holds few such runs, and only they are
    decoded."""
    shortest = min(len(s.key) for s in secrets)
    if not _has_run(text, shortest):
        return False  # the common case, decided at the speed of a byte scan
    for run in _KEY_FORM_RUN.finditer(text):
        if run.end() - run.start() >= shortest and _search(run.group(), secrets):
            return True
    return False


def _search(text: str, secrets: list) -> bool:
    """Whether any key is in ``text``, or in a text reached from it by
    undoing one encoding at a time, at most :data:`ECHO_ROUNDS` times. In a
    text reached by fewer than :data:`ECHO_ROUNDS` decoders the key may be
    written with each character plain or one escape (:func:`_matcher`, one
    more layer); in one reached by :data:`ECHO_ROUNDS` it must be plain, so
    no more than three layers are ever undone.

    The three decoders are alternatives, not a pipeline: every decoder is
    applied to every text considered, and a text is never replaced by its
    decoded form, so a decoder that destroys a match (a ``%`` before a key
    that begins with two hex digits) cannot hide one another decoder would
    find. At most 1 + 3 + 9 + 27 texts are considered, fewer after
    duplicates (recognised by digest) are dropped; a decoder is applied
    only where its character is present, so a text without ``%``, ``&`` or
    ``\\`` is considered once. The walk is depth first, so at most
    :data:`ECHO_ROUNDS` + 1 decoded texts are alive at once."""
    if _matches(text, secrets):
        return True
    if not ("%" in text or "&" in text or "\\" in text):
        return False
    explored: dict = {_digest(text): ECHO_ROUNDS}
    stack = [(text, ECHO_ROUNDS, iter(_UNDO))]
    while stack:
        current, left, undo = stack[-1]
        step = next(undo, None)
        if step is None:
            stack.pop()
            continue
        trigger, decode = step
        if trigger.search(current) is None:
            continue
        decoded = decode(current)
        if decoded == current:
            continue
        mark = _digest(decoded)
        if explored.get(mark, -1) >= left - 1:
            continue
        explored[mark] = left - 1
        if _matches(decoded, secrets, escapes=left > 1):
            return True
        if left > 1:
            stack.append((decoded, left - 1, iter(_UNDO)))
    return False


def _redact_text(text: str, secrets: list) -> str:
    """``text`` with every key in ``secrets`` removed: each occurrence
    written plainly or under one layer (:func:`_matcher`) is replaced by
    ``[redacted]``; if a key is still recognised in what remains (it was
    found only after decoding, so its exact place cannot be cut out), the
    whole text is replaced by :data:`WITHHELD`. One recognition with
    :func:`reply_echoes`: a text is redacted exactly when that would find a
    key in it."""
    for secret in secrets:
        text = secret.pattern.sub(REDACTED, text)
    overlap = _overlap(max(len(s.key) for s in secrets))
    return WITHHELD if _long_text(text, secrets, overlap) else text


def reply_echoes(credentials: Iterable, *, body: Any = None, parsed: Any = None, headers: Any = None) -> bool:
    """Whether a reply repeats any of ``credentials``: the one check every
    engine and transport makes before any of a reply is used.

    ``body`` is the raw reply body (bytes, or text), ``parsed`` what it was
    parsed into (any nesting of mappings, sequences and text), ``headers``
    the response headers (a mapping or ``(name, value)`` pairs); each may
    be None. Each key is looked for in:

    * the raw body read as UTF-8, or as UTF-16 when it begins with a
      byte-order mark, and the raw body with every NUL byte removed (which
      finds a key written in UTF-16 without a mark);
    * every text of ``parsed``, mapping keys included;
    * every header name and value.

    **What is found.** In each of those texts, and in every text reached
    from it by undoing one encoding at a time, at most :data:`ECHO_ROUNDS`
    (three) times, each undone over the whole text: percent-encoding (as
    UTF-8), HTML character references (named, decimal and hexadecimal) and
    JSON string escapes (``\\uXXXX`` and the one-character escapes), the
    key is looked for in any letter case with each of its characters
    written plainly or as one escape of those kinds (percent, ``\\u00XX``,
    ``&#NN;`` or ``&#xNN;``), in any mix. Every decoder is tried on every
    text considered; none replaces another's result. So the key is found
    under up to three layers of encoding, where the innermost layer may
    encode each character its own way (or leave it plain) and each other
    layer is one of the three encodings applied to every character of what
    it encodes, whatever text stands before or after it, with one
    exception: a backslash just before an outer layer of JSON escapes
    escapes that layer's first backslash, and the text then says something
    else (an escaped backslash and the letter ``u``).

    **That list is the promise.** A key in any other form is not detected:
    base64 or any other binary-to-text encoding, compression, encryption,
    hashing, a key split across two texts, reversed or interleaved, or
    more than three layers of encoding.

    **Memory.** A long body, or a long text, is read in windows of
    :data:`ECHO_WINDOW` (larger only when a key's longest form needs it),
    each sharing with the next enough to hold the key in its most expanded
    promised form (three layers, each at most :data:`ECHO_EXPANSION`
    characters for one; written in UTF-16). Short texts are read together,
    a window at a time. What the check builds is a small multiple of one
    window, however large the reply. A form longer than that overlap (a
    character reference padded with many leading zeros, say) is found only
    when it does not cross a window edge."""
    secrets = []
    for credential in credentials:
        if credential is None:
            continue
        if not isinstance(credential, Credential):
            raise TypeError("reply_echoes() checks Credential values")
        secrets.append(credential._secret())
    if not secrets:
        return False
    overlap = _overlap(max(len(s.key) for s in secrets))
    if body is not None:
        if isinstance(body, str):
            if _long_text(body, secrets, overlap):
                return True
        elif _body_texts(body, secrets, overlap):
            return True
    if parsed is not None and _parsed_texts(_texts(parsed), secrets, overlap):
        return True
    if headers is not None:
        pairs = headers.items() if isinstance(headers, Mapping) else headers
        if _parsed_texts(_texts(list(pairs)), secrets, overlap):
            return True
    return False


# --------------------------------------------------------------------------
# Redacting a whole record
# --------------------------------------------------------------------------

_UNREDACTABLE = object()
#: How deep :func:`redact_record` descends; anything deeper than this, other
#: than a number, a flag or None, is replaced by :data:`WITHHELD`.
REDACT_DEPTH = 64
_ATOMS = (bool, int, float, complex, enum.Enum, type(None))


def _rewrite(value: Any, redact: Callable[[Any], Any], depth: int) -> tuple:
    """``(new value, changed)``; the new value is :data:`_UNREDACTABLE` for
    an object holding a key that cannot be rebuilt without it."""
    if isinstance(value, str):
        new = redact(value)
        return new, new != value
    if isinstance(value, (bytes, bytearray)):
        # Read as UTF-8 (with replacement) for the check; what is rewritten
        # keeps its type.
        text = bytes(value).decode("utf-8", "replace")
        new = redact(text)
        if new == text:
            return value, False
        return type(value)(new.encode("utf-8")), True
    if isinstance(value, _ATOMS):
        return value, False
    if depth > REDACT_DEPTH:
        return WITHHELD, True
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        changes = {}
        for f in dataclasses.fields(value):
            if not f.init:
                continue
            new, changed = _rewrite(getattr(value, f.name), redact, depth + 1)
            if changed:
                changes[f.name] = None if new is _UNREDACTABLE else new
        if not changes:
            return value, False
        try:
            return dataclasses.replace(value, **changes), True
        except Exception:  # noqa: BLE001 - a part that cannot be rebuilt is dropped by its holder
            return _UNREDACTABLE, True
    if isinstance(value, (tuple, list)):
        items, any_changed = [], False
        for item in value:
            new, changed = _rewrite(item, redact, depth + 1)
            any_changed = any_changed or changed
            if new is not _UNREDACTABLE:
                items.append(new)
        if not any_changed:
            return value, False
        return (tuple(items) if isinstance(value, tuple) else items), True
    if isinstance(value, Mapping):
        pairs, any_changed = [], False
        for k, v in value.items():
            nk, ck = _rewrite(k, redact, depth + 1)
            nv, cv = _rewrite(v, redact, depth + 1)
            any_changed = any_changed or ck or cv
            if nk is not _UNREDACTABLE and nv is not _UNREDACTABLE:
                pairs.append((nk, nv))
        if not any_changed:
            return value, False
        out = dict(pairs)
        if not isinstance(value, dict):
            out = types.MappingProxyType(out)
        return out, True
    return value, False


def redact_record(value: Any, redact: Callable[[Any], Any]) -> Any:
    """``value`` with ``redact`` applied to every text in it: each text
    field of a dataclass (an :class:`~cendat.contracts.Issue`, a
    :class:`~cendat.contracts.FailureRecord`, an event, ...), at any depth,
    through tuples, lists and mappings (keys included). What holds no text
    to change is returned as it is, the same object.

    A nested value that cannot be rebuilt once its text is redacted (a
    product reference whose dataset held a key, say) is replaced by None in
    its holder, or left out of a sequence. A ``ValueError`` is raised only
    when ``value`` itself cannot be rebuilt: the caller must then not
    publish it.

    ``bytes`` and ``bytearray`` values are read as UTF-8 (with replacement)
    and redacted like text; a rewritten one keeps its type. Any other
    object that is neither a dataclass nor a tuple, list or mapping (and
    not a number, a flag, an enumeration member or None) passes through as
    it is, unread.

    It descends :data:`REDACT_DEPTH` levels. Anything deeper (other than a
    number, a flag or None) is replaced by :data:`WITHHELD`, whether or not
    it holds a key: it is never passed through unread.

    The one helper every place that publishes or stores a record uses: the
    engine's failures, notices, coverage, a failed run's issues and every
    event."""
    new, _ = _rewrite(value, redact, 0)
    if new is _UNREDACTABLE:
        raise ValueError("a record that holds the key could not be rebuilt without it")
    return new


class CancelToken:
    """A one-way flag: :meth:`cancel` sets it; :attr:`cancelled` reads it.

    Safe to use from any thread. The flag is set before any callback runs.
    Callbacks registered with :meth:`on_cancel` run once, on the thread that
    cancels (or at once, if the token is already cancelled), outside any
    lock. A callback that raises never stops the others or the cancellation:
    an ``Exception`` is ignored, and any other ``BaseException`` is raised
    again once every callback has run.

    **Subscription is internal to the engine.** :meth:`on_cancel` is how the
    engine's own waits (and a transport's) learn of a cancel; its callbacks
    only wake a waiter (the ``set`` of a ``threading.Event``), never more. A
    caller stops a run through :meth:`cendat.engine.Run.cancel` and a
    preview through the token it passed to ``plan()``, and never subscribes
    to a token the engine made. :meth:`cancel_and_wake` (what
    ``Run.cancel()`` uses) runs only such wakes on the cancelling thread and
    hands anything else to the caller to run elsewhere, so the thread that
    cancels never runs another's code and never blocks.
    """

    __slots__ = ("_event", "_lock", "_callbacks")

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._callbacks: list = []

    def __repr__(self) -> str:
        return f"CancelToken(cancelled={self.cancelled})"

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def cancel(self) -> None:
        """Set the flag, then run the callbacks. Safe to repeat."""
        self.cancel_deferred()()

    def cancel_deferred(self) -> Callable[[], None]:
        """Set the flag at once and return a function that runs the
        callbacks that were registered (once). For a caller that must not
        wait on callbacks, such as an engine that is closing."""
        with self._lock:
            if self._event.is_set():
                return lambda: None
            self._event.set()
            callbacks, self._callbacks = self._callbacks, []

        def run() -> None:
            taken = []
            while True:  # list.pop is atomic: each callback runs once, whoever calls
                try:
                    taken.append(callbacks.pop(0))
                except IndexError:
                    break
            _run_callbacks(taken)

        return run

    def cancel_and_wake(self) -> Optional[Callable[[], None]]:
        """Set the flag at once, wake every waiter subscribed with an
        event's ``set`` (on this thread: it cannot block), and return a
        function that runs every other callback that was registered (once),
        or None when there is none. Safe to repeat: once cancelled, None.
        For a caller that must never block or run another's code, such as
        an application's user-interface thread cancelling a run."""
        with self._lock:
            if self._event.is_set():
                return None
            self._event.set()
            callbacks, self._callbacks = self._callbacks, []
        wakes = [c for c in callbacks if _is_wake(c)]
        rest = [c for c in callbacks if not _is_wake(c)]
        for wake in wakes:
            wake()  # a plain event's set: it cannot block or raise
        if not rest:
            return None

        def run() -> None:
            taken = []
            while True:  # list.pop is atomic: each callback runs once, whoever calls
                try:
                    taken.append(rest.pop(0))
                except IndexError:
                    break
            _run_callbacks(taken)

        return run

    def off(self, callback: Callable[[], None]) -> None:
        """Unregister ``callback`` (compared by equality, as a bound method
        is), if it is registered: how a subscription is undone when the
        function :meth:`on_cancel` returned was never received."""
        with self._lock:
            try:
                self._callbacks.remove(callback)
            except ValueError:
                pass

    def wait(self, timeout: Optional[float] = None) -> bool:
        """Block until cancelled or ``timeout`` seconds pass. Returns whether
        the token is cancelled."""
        return self._event.wait(timeout)

    def on_cancel(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Run ``callback`` when the token is cancelled. Returns a function that
        unregisters it."""
        with self._lock:
            if not self._event.is_set():
                self._callbacks.append(callback)

                def remove() -> None:
                    with self._lock:
                        try:
                            self._callbacks.remove(callback)
                        except ValueError:
                            pass

                return remove
        _run_callbacks([callback])
        return lambda: None


def _run_callbacks(callbacks: list) -> None:
    pending: Optional[BaseException] = None
    for callback in callbacks:
        try:
            callback()
        except Exception:  # noqa: BLE001 - a callback can never break cancellation
            pass
        except BaseException as exc:  # noqa: BLE001 - raised again after the rest have run
            if pending is None:
                pending = exc
    if pending is not None:
        raise pending


def _is_wake(callback: Any) -> bool:
    """Whether ``callback`` only wakes a waiter: the ``set`` of a
    ``threading.Event`` (not of a subclass that changes it). Such a
    callback cannot block and runs no caller's code."""
    return getattr(callback, "__func__", None) is threading.Event.set and isinstance(
        getattr(callback, "__self__", None), threading.Event)
