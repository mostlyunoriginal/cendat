"""The check that no API key goes into anything the app writes. No Qt.

Before any text of the app's goes into a file (a recipe, a tab's name, view
state, a library item's name, a setting), the exact bytes about to be
written are checked against every credential the app holds, with the
engine's own recognition (:meth:`cendat.engine.Credential.occurs_in`: any
letter case, each character plain or escaped, under up to three layers of
percent-encoding, HTML character references and JSON escapes). A file that
would hold one is refused with ``StoreError`` (``code="key"``) and nothing
is written. The message names the thing refused, never the key.

The credentials come from a callable (the app's
:class:`~cendat_gui.store.key.CredentialProvider` passes its
``credentials``), read at each check, so a key entered later is looked for
from then on.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from typing import Any

from .jsonfile import StoreError


class KeyGuard:
    def __init__(self, credentials: Callable[[], Iterable[Any]] | None = None) -> None:
        self._credentials = credentials or (lambda: ())

    def holds_key(self, data: Any) -> bool:
        """Whether ``data`` (text, bytes or a JSON value) holds a key held now."""
        credentials = tuple(self._credentials())
        if not credentials:
            return False
        if isinstance(data, (bytes, bytearray, memoryview)):
            text = bytes(data).decode("utf-8", errors="replace")
        elif isinstance(data, str):
            text = data
        else:
            text = json.dumps(data, ensure_ascii=False, allow_nan=False)
        return any(credential.occurs_in(text) for credential in credentials)

    def check(self, data: Any, what: str, path: Any = None) -> None:
        """Refuse ``data`` (``StoreError``, ``code="key"``) if it holds a key."""
        if self.holds_key(data):
            raise StoreError(
                f"The {what} contains the Census API key, so it was not saved. Remove the key from it and save again.",
                path=path,
                code="key",
            )


#: A guard with no credentials: what a caller that holds none passes.
NO_KEYS = KeyGuard()
