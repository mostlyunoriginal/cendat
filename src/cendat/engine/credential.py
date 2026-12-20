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
docstring for exactly what it finds, and what it does not).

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

_KEY_RE = re.compile(r"[A-Za-z0-9]{%d,%d}" % (MIN_KEY_LENGTH, MAX_KEY_LENGTH))
REDACTED = "[redacted]"


class _Secret:
    """What a credential holds, kept outside the credential object itself."""

    __slots__ = ("key", "pattern")

    def __init__(self, key: str) -> None:
        self.key = key
        self.pattern = _pattern(key)


# The values live here, keyed by the credential object, so that nothing
# reachable from the object (slots, state, reduction) carries them.
_SECRETS: "weakref.WeakKeyDictionary[Credential, _Secret]" = weakref.WeakKeyDictionary()
_SECRETS_LOCK = threading.Lock()


def _pattern(key: str) -> "re.Pattern[str]":
    """A pattern matching ``key`` in any letter case, each character written
    plainly, percent-encoded (either hex case) or as a JSON ``\\u00XX``
    escape, in any mix. Its cost is linear in the text searched (at most the
    key's length of steps per position)."""
    parts = []
    for ch in key:
        forms = {ch.lower(), ch.upper()}
        alternatives = [re.escape(ch)]
        for c in sorted(forms):
            alternatives.append(f"%{ord(c):02x}")
            alternatives.append(f"\\\\u00{ord(c):02x}")
        parts.append("(?:" + "|".join(alternatives) + ")")
    return re.compile("".join(parts), re.IGNORECASE)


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
        """Whether the key appears in ``data`` (text or bytes) in any letter
        case, plainly, percent-encoded (every byte or some, either hex case)
        or as JSON ``\\u`` escapes, in any mix."""
        text = _text_of(data)
        if text is None:
            return False
        return self._secret().pattern.search(text) is not None

    def redact(self, text: Any) -> Any:
        """``text`` with every occurrence of the key, in every form
        :meth:`occurs_in` finds, replaced by ``[redacted]``. Anything that is
        not text is returned unchanged."""
        if not isinstance(text, str):
            return text
        return self._secret().pattern.sub(REDACTED, text)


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

    def credentials(self) -> tuple:
        """Every credential held now: what a reply is checked against
        (:func:`reply_echoes`) and what text is redacted against."""
        return tuple(self._credentials())

    def redact(self, text: Any) -> Any:
        """``text`` redacted against every credential held."""
        if not isinstance(text, str):
            return text
        for credential in self._credentials():
            text = credential.redact(text)
        return text

    def occurs_in(self, data: Any) -> bool:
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

#: How many rounds of undoing percent-encoding, HTML character references and
#: JSON string escapes :func:`reply_echoes` makes.
ECHO_ROUNDS = 3

_JSON_ESCAPE_RE = re.compile(r'\\(?:u([0-9A-Fa-f]{4})|(["\\/bfnrt]))')
_JSON_SIMPLE = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
_BOM_UTF8 = b"\xef\xbb\xbf"


def _json_unescape(text: str) -> str:
    if "\\" not in text:
        return text

    def one(m: "re.Match[str]") -> str:
        if m.group(1) is not None:
            return chr(int(m.group(1), 16))
        return _JSON_SIMPLE[m.group(2)]

    return _JSON_ESCAPE_RE.sub(one, text)


def _percent_decode(text: str) -> str:
    return unquote(text, encoding="utf-8", errors="replace") if "%" in text else text


def _html_decode(text: str) -> str:
    return html.unescape(text) if "&" in text else text


_UNDO = (_percent_decode, _html_decode, _json_unescape)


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
    most expanded accepted form (:data:`ECHO_ROUNDS` layers, each
    :data:`ECHO_EXPANSION` times longer), written in UTF-16, lies whole
    inside one window."""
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
        if start + window >= length:
            return
        start += step


def _body_texts(raw: Any, keys: list, overlap: int) -> bool:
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
        if _found(chunk.decode(codec, errors="replace"), keys):
            return True
        if b"\x00" in chunk and _found(chunk.replace(b"\x00", b"").decode("utf-8", errors="replace"), keys):
            return True
        del chunk
    return False


def _long_text(text: str, keys: list, overlap: int) -> bool:
    window = _window(overlap)
    return any(_found(text[start:stop], keys) for start, stop in _windows(len(text), window, overlap))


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


def _parsed_texts(texts: Iterable, keys: list, overlap: int) -> bool:
    """Whether a key is in any of ``texts``. Short texts are scanned
    together, a window's worth at a time (joined by NUL, which no key
    holds); a long one is scanned in windows of its own."""
    window = _window(overlap)
    batch: list = []
    size = 0
    for text in texts:
        if not isinstance(text, str):
            if _body_texts(text, keys, overlap):
                return True
            continue
        if len(text) > window:
            if _long_text(text, keys, overlap):
                return True
            continue
        batch.append(text)
        size += len(text) + 1
        if size >= window:
            if _found("\x00".join(batch), keys):
                return True
            batch, size = [], 0
    return bool(batch) and _found("\x00".join(batch), keys)


def _found(text: str, keys: list) -> bool:
    """Whether any of ``keys`` (lower case) is in ``text``, or in what
    undoing up to :data:`ECHO_ROUNDS` rounds of encoding makes of it, in
    any letter case."""
    current = text
    if any(k in current.lower() for k in keys):
        return True
    for _ in range(ECHO_ROUNDS):
        changed = False
        for undo in _UNDO:
            undone = undo(current)
            if undone != current:
                current = undone
                changed = True
                if any(k in current.lower() for k in keys):
                    return True
        if not changed:
            return False
    return False


def reply_echoes(credentials: Iterable, *, body: Any = None, parsed: Any = None, headers: Any = None) -> bool:
    """Whether a reply repeats any of ``credentials``: the one check every
    engine and transport makes before any of a reply is used.

    ``body`` is the raw reply body (bytes, or text), ``parsed`` what it was
    parsed into (any nesting of mappings, sequences and text), ``headers``
    the response headers (a mapping or ``(name, value)`` pairs); each may
    be None. Each key is looked for, in any letter case, in:

    * the raw body read as UTF-8, or as UTF-16 when it begins with a
      byte-order mark, and the raw body with every NUL byte removed (which
      finds a key written in UTF-16 without a mark);
    * every text of ``parsed``, mapping keys included;
    * every header name and value;

    each as it is and after undoing, in this order and repeated for up to
    :data:`ECHO_ROUNDS` rounds: percent-encoding, HTML character references
    (named, decimal and hexadecimal), JSON string escapes (``\\uXXXX`` and
    the one-character escapes). So the key written plainly, or wrapped in
    up to three layers of any mix of those encodings, is found.

    **That list is the promise.** A key in any other form is not detected:
    base64 or any other binary-to-text encoding, compression, encryption,
    hashing, a key split across two texts, reversed or interleaved, or
    more than three layers of encoding.

    **Memory.** A long body, or a long text, is read in windows of
    :data:`ECHO_WINDOW` (larger only when a key's longest form needs it),
    each sharing with the next enough to hold the key in its most expanded
    accepted form (each layer at most :data:`ECHO_EXPANSION` characters for
    one; written in UTF-16). Short texts are read together, a window at a
    time. What the check builds is a small multiple of one window, however
    large the reply. A form longer than that overlap (a character reference
    padded with many leading zeros, say) is found only when it does not
    cross a window edge."""
    keys = []
    for credential in credentials:
        if credential is None:
            continue
        if not isinstance(credential, Credential):
            raise TypeError("reply_echoes() checks Credential values")
        keys.append(credential._secret().key.lower())
    if not keys:
        return False
    overlap = _overlap(max(len(k) for k in keys))
    if body is not None:
        if isinstance(body, str):
            if _long_text(body, keys, overlap):
                return True
        elif _body_texts(body, keys, overlap):
            return True
    if parsed is not None and _parsed_texts(_texts(parsed), keys, overlap):
        return True
    if headers is not None:
        pairs = headers.items() if isinstance(headers, Mapping) else headers
        if _parsed_texts(_texts(list(pairs)), keys, overlap):
            return True
    return False


# --------------------------------------------------------------------------
# Redacting a whole record
# --------------------------------------------------------------------------

_UNREDACTABLE = object()
_ATOMS = (bool, int, float, complex, bytes, enum.Enum, type(None))


def _rewrite(value: Any, redact: Callable[[Any], Any], depth: int) -> tuple:
    """``(new value, changed)``; the new value is :data:`_UNREDACTABLE` for
    an object holding a key that cannot be rebuilt without it."""
    if isinstance(value, str):
        new = redact(value)
        return new, new != value
    if isinstance(value, _ATOMS) or depth > 64:
        return value, False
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
