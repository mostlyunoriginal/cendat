"""What the user reads when something goes wrong. No Qt here.

:func:`describe` is the one function that turns an error into text for the
window. An engine error carries issues, each with a code, a message, the
field of the query it concerns and a path inside it; they are said in the
user's terms ("In the geographies: ..."), at most a few of them. The app's
own errors (a file that could not be read, the store's ``StoreError``) say
their message. Anything else is a programming error: it is not described
here (its text may say nothing useful), :func:`unexpected` gives the short
"something went wrong" line with where the log is, and the caller logs the
traceback (:mod:`cendat_gui.applog`).

No text made here quotes a key: issues never carry one (the engine redacts
them), and the guard in :mod:`cendat_gui.applog` redacts what reaches the
log.
"""

from __future__ import annotations

from typing import Any, Optional

from cendat.contracts import CendatError

from .controller import ControllerError
from .store import StoreError

#: How many of an error's issues are said; the rest are counted.
MAX_ISSUES = 3

#: The query's fields, as the query pane names them.
FIELDS = {
    "products": "product",
    "vintages": "vintages",
    "levels": "geographies",
    "geography": "geographies",
    "scope": "geographies",
    "within": "geographies",
    "variables": "variables",
    "groups": "variables",
    "targets": "query",
    "options": "options",
    "settings": "run settings",
    "credential": "key",
    "key": "key",
}

#: Codes that mean the key is missing or refused: the fix is the key dialog.
KEY_CODES = ("credential.missing", "credential.invalid", "invalid_key", "transport.invalid_key")
#: Of those, the codes that mean a key was given and the service refused it
#: (as opposed to no key at all).
KEY_REFUSED_CODES = ("credential.invalid", "invalid_key", "transport.invalid_key")


def _where(issue: Any) -> str:
    field = getattr(issue, "field", None)
    if not field:
        return ""
    return FIELDS.get(field, field.replace("_", " "))


def issue_text(issue: Any) -> str:
    message = (getattr(issue, "message", "") or "").strip() or "The engine refused this."
    where = _where(issue)
    return f"In the {where}: {message}" if where else message


#: The query pane's field for each field an issue names.
PANE_FIELDS = {
    "products": "product",
    "vintages": "vintages",
    "levels": "levels",
    "geography": "within",
    "scope": "within",
    "within": "within",
    "variables": "variables",
    "groups": "variables",
    "targets": "variables",
    "options": "options",
}


def pane_field(issue: Any) -> str:
    """The query pane's field an issue is shown at (``product``,
    ``vintages``, ``levels``, ``within``, ``variables`` or ``options``)."""
    return PANE_FIELDS.get(getattr(issue, "field", None) or "", "product")


def issue_at_field(issue: Any) -> str:
    """An issue said at its field: the field is where it is shown, so it is
    not named; the value it concerns leads when it has one."""
    message = (getattr(issue, "message", "") or "").strip() or "The engine refused this."
    value = getattr(issue, "value", None)
    if isinstance(value, str) and value and value not in message and len(value) <= 80:
        return f"{value}: {message}"
    return message


def issues_by_field(issues: Any) -> dict:
    """``{pane field: [text, ...]}`` for the engine's issues, each field's
    in order, at most :data:`MAX_ISSUES` texts and a count of the rest."""
    out: dict = {}
    for issue in issues or ():
        out.setdefault(pane_field(issue), []).append(issue_at_field(issue))
    for field, texts in out.items():
        if len(texts) > MAX_ISSUES:
            more = len(texts) - MAX_ISSUES
            out[field] = texts[:MAX_ISSUES] + [f"…and {more} more problem{'s' if more != 1 else ''}."]
    return out


def failure_at_field(exc: BaseException) -> str:
    """Why something a field needs could not be had, said at that field:
    an engine error's first issue without naming the field (it is shown
    there), anything else as :func:`describe` says it."""
    issues = tuple(getattr(exc, "issues", ()) or ()) if isinstance(exc, CendatError) else ()
    if issues:
        return (getattr(issues[0], "message", "") or "").strip() or "The engine refused this."
    return describe(exc)


def describe(exc: BaseException) -> str:
    """Text for the user, for an error the app expects (see the module
    docstring); a programming error gets :func:`unexpected`'s text."""
    if isinstance(exc, CendatError):
        issues = tuple(getattr(exc, "issues", ()) or ())
        if not issues:
            return "The engine refused this, and gave no reason."
        lines = [issue_text(i) for i in issues[:MAX_ISSUES]]
        if len(issues) > MAX_ISSUES:
            more = len(issues) - MAX_ISSUES
            lines.append(f"…and {more} more problem{'s' if more != 1 else ''}.")
        return "\n".join(lines)
    if isinstance(exc, StoreError):
        return exc.message
    if isinstance(exc, ControllerError):
        return str(exc)
    if isinstance(exc, OSError):
        name = type(exc).__name__
        reason = exc.strerror or name
        return f"A file could not be read or written ({reason})."
    return unexpected(None)


#: Why something did not arrive, in the user's words, by the engine's
#: failure kind. A kind not listed gets :data:`FAILURE_FALLBACK`: an
#: internal name is never shown.
FAILURE_TEXT = {
    "error_object": "the Census API answered with an error",
    "server_error": "the Census API had a server error each time it was asked",
    "http_error": "the Census API refused the request",
    "unexpected_status": "the Census API gave an answer the app does not expect",
    "connection_error": "the connection to the Census API failed",
    "certificate_unverified": "the secure connection could not be verified (a network that inspects encrypted "
                              "traffic does this)",
    "invalid_key": "the Census API refused the key",
    "malformed_reply": "the reply could not be read",
    "schema_mismatch": "the reply did not have the expected columns",
    "redirect": "the Census API sent the request elsewhere",
    "cancelled": "the run was cancelled before it arrived",
    "not_attempted": "the run stopped before it was asked for",
    "limit_exceeded": "a limit of the run was reached",
    "lookup_failed": "the places inside it could not be listed",
    "parent_not_listable": "the places inside it cannot be listed",
    "geometry_unavailable": "boundaries are not available",
    "geometry_unsupported": "boundaries are not offered for this geography",
    "incomplete_geometry": "some boundaries did not arrive",
    "chunk_join_failed": "the parts of a wide request could not be joined",
    "level_mismatch": "the reply was for other places",
    "listing_conflict": "two listings of the places disagreed",
    "code_unconfirmed": "the places asked for could not be confirmed",
    "exception": "something went wrong inside the engine",
}
FAILURE_FALLBACK = "it did not arrive"


def failure_text(kind: Optional[str]) -> str:
    """Why a piece of a result is missing, said for the user."""
    return FAILURE_TEXT.get(kind or "", FAILURE_FALLBACK)


def needs_key(exc: Optional[BaseException]) -> bool:
    """Whether the fix for ``exc`` is the key dialog, not a retry."""
    if exc is None:
        return False
    for issue in getattr(exc, "issues", ()) or ():
        code = getattr(issue, "code", "") or ""
        if code in KEY_CODES or code.startswith("credential."):
            return True
    return False


def key_refused(exc: Optional[BaseException]) -> bool:
    """Whether ``exc`` says the service refused the key that was given (the
    fix is another key), told from the issues' codes alone: a missing key
    (``credential.missing``) is not a refused one."""
    if exc is None:
        return False
    return any((getattr(issue, "code", "") or "") in KEY_REFUSED_CODES for issue in getattr(exc, "issues", ()) or ())


def unexpected(log_path: Any) -> str:
    """The short line for a programming error."""
    where = f" Details were written to {log_path}." if log_path else " Details were written to the app's log."
    return "Something went wrong inside the app; it is still running." + where
