"""The app's log file, guarded against the key. No Qt here.

:func:`open_log` attaches one file handler to the ``cendat_gui`` logger (and
the engine's ``cendat`` logger), writing ``logs/cendat-gui.log`` in the
app's data directory. Every record passes :class:`KeyFilter` first: its
message, its arguments and its formatted traceback are rewritten with each
key the app holds redacted (:meth:`cendat.engine.Credential.redact`), so a
key that reached an exception's text by some path the app did not foresee
still does not reach the file.

:func:`log_unexpected` writes a programming error with its traceback and
returns the short text the window shows (:func:`cendat_gui.errors.unexpected`).
"""

from __future__ import annotations

import logging
import traceback
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from .errors import unexpected

LOGGER = "cendat_gui"
ENGINE_LOGGER = "cendat"
FILE_NAME = "cendat-gui.log"
MAX_BYTES = 2_000_000
BACKUPS = 2


def _redact(text: str, credentials: Iterable[Any]) -> str:
    for credential in credentials:
        try:
            text = credential.redact(text)
        except Exception:  # noqa: BLE001 - a credential that cannot redact: drop the text instead
            return "[text withheld: it could not be checked for the key]"
    return text


class KeyFilter(logging.Filter):
    """Redacts every key the app holds from a record before it is written."""

    def __init__(self, credentials: Callable[[], Iterable[Any]]) -> None:
        super().__init__()
        self._credentials = credentials

    def filter(self, record: logging.LogRecord) -> bool:
        credentials = tuple(self._credentials())
        if not credentials:
            return True
        message = record.getMessage()
        if record.exc_info and not record.exc_text:
            record.exc_text = "".join(traceback.format_exception(*record.exc_info))
        record.msg = _redact(message, credentials)
        record.args = None
        if record.exc_text:
            record.exc_text = _redact(record.exc_text, credentials)
        record.exc_info = None  # formatted (and redacted) above
        if record.stack_info:
            record.stack_info = _redact(record.stack_info, credentials)
        return True


class AppLog:
    """The open log file. :meth:`close` detaches it."""

    def __init__(self, path: Optional[Path], handler: Optional[logging.Handler]) -> None:
        self.path = path
        self._handler = handler

    def close(self) -> None:
        handler, self._handler = self._handler, None
        if handler is None:
            return
        for name in (LOGGER, ENGINE_LOGGER):
            logging.getLogger(name).removeHandler(handler)
        try:
            handler.close()
        except Exception:  # noqa: BLE001
            pass


def open_log(data_dir: Any, credentials: Callable[[], Iterable[Any]]) -> AppLog:
    """Start writing the app's log under ``data_dir``. A log that cannot be
    opened (a read-only folder) leaves the app without one, not stopped."""
    from logging.handlers import RotatingFileHandler

    folder = Path(data_dir) / "logs"
    path = folder / FILE_NAME
    try:
        folder.mkdir(parents=True, exist_ok=True)
        handler: logging.Handler = RotatingFileHandler(path, maxBytes=MAX_BYTES, backupCount=BACKUPS, encoding="utf-8",
                                                       delay=True)
    except OSError:
        return AppLog(None, None)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(threadName)s: %(message)s"))
    handler.addFilter(KeyFilter(credentials))
    handler.setLevel(logging.INFO)
    for name in (LOGGER, ENGINE_LOGGER):
        logger = logging.getLogger(name)
        logger.addHandler(handler)
        if logger.level == logging.NOTSET or logger.level > logging.INFO:
            logger.setLevel(logging.INFO)
    return AppLog(path, handler)


def log_unexpected(exc: BaseException, log: Optional[AppLog], where: str = "") -> str:
    """Write ``exc`` with its traceback to the log; the text to show."""
    logging.getLogger(LOGGER).error("unexpected error%s", f" in {where}" if where else "",
                                    exc_info=(type(exc), exc, exc.__traceback__))
    return unexpected(None if log is None else log.path)
