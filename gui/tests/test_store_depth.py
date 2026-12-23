"""A file of the app's nested past the engine's bound is refused with the
same error whether or not the JSON parser would have coped with its depth.

Where the parser has stack enough (some builds of Python do; a thread with
a large stack does on any build) very deep text parses; the refusal must
not depend on that."""

import threading

import pytest
from cendat.contracts._json import MAX_DEPTH

from cendat_gui.store import jsonfile
from cendat_gui.store.jsonfile import StoreError

DEEP = b"[" * 100_000 + b"]" * 100_000
NESTED = "nested too deeply"


def _refusal(data):
    try:
        jsonfile.parse(data, what="settings file")
    except StoreError as exc:
        return exc.message
    return None


def test_a_deep_file_is_refused_alike_whether_or_not_the_parser_could_cope():
    ordinary = _refusal(DEEP)
    assert ordinary is not None and NESTED in ordinary
    try:
        old = threading.stack_size(512 * 1024 * 1024)
    except (ValueError, RuntimeError):  # pragma: no cover - a platform that refuses a large stack
        pytest.skip("this platform does not allow a thread with a large stack")
    found = {}
    try:
        worker = threading.Thread(target=lambda: found.setdefault("message", _refusal(DEEP)))
        worker.start()
    finally:
        threading.stack_size(old)
    worker.join()
    assert found == {"message": ordinary}


def _levels(n, kinds="{"):
    """A JSON object whose innermost container is ``n`` levels below the
    top-level one, the containers below taken in turn from ``kinds``."""
    opening, closing = '{"a": ', "}"
    for i in range(n):
        if kinds[i % len(kinds)] == "[":
            opening, closing = opening + "[", "]" + closing
        else:
            opening, closing = opening + '{"a": ', "}" + closing
    inner = "1" if opening.endswith(": ") else ""
    return (opening + inner + closing).encode("utf-8")


@pytest.mark.parametrize("kinds", ["{", "[", "[{"])
def test_the_engines_bound_is_read_and_one_more_level_is_refused(kinds):
    document = jsonfile.parse(_levels(MAX_DEPTH, kinds), what="session file")
    assert isinstance(document, dict) and "a" in document
    message = _refusal(_levels(MAX_DEPTH + 1, kinds))
    assert message is not None and NESTED in message


@pytest.mark.parametrize("text", [
    '{"label": "' + "[" * 100_000 + '"}',
    '{"label": "\\"' + "{" * 100_000 + '"}',
    '{"label": "\\\\", "x": "' + "[" * 100_000 + '"}',
])
def test_brackets_inside_text_do_not_count_as_nesting(text):
    assert set(jsonfile.parse(text.encode("utf-8"), what="recents file")) >= {"label"}


def test_an_escaped_backslash_ends_before_the_quote_so_what_follows_counts():
    data = b'{"label": "\\\\", "x": ' + _levels(MAX_DEPTH) + b"}"
    message = _refusal(data)
    assert message is not None and NESTED in message


def test_a_parser_that_still_runs_out_of_stack_gives_the_same_message(monkeypatch):
    import types

    def recurse(*args, **kwargs):
        raise RecursionError

    monkeypatch.setattr(jsonfile, "json", types.SimpleNamespace(loads=recurse))
    message = _refusal(b'{"a": [1]}')
    assert message is not None and NESTED in message
