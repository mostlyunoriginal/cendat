"""A second launch hands its files to the first, and exits. No Qt here.

The first process (the one holding the store's instance lock) listens on a
local socket (``127.0.0.1``, a port the system picks) and writes where, with
a random token, to ``handover.json`` in the data directory, readable by the
user only. A second launch finds the lock held, reads that file, connects,
sends ``{"token": ..., "files": [...]}`` and exits; the first checks the
token and passes the files on (from its listening thread: the receiver
queues them and asks for a wake-up, it does not touch a widget).

Nothing is run because of a hand-over: the files are opened as query files,
and a query file never runs by itself. A connection that does not carry the
token is ignored. Only the paths travel, at most :data:`MAX_FILES` of them.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import secrets
import socket
import threading
from pathlib import Path
from typing import Any, Callable, Optional

log = logging.getLogger("cendat_gui.handover")

FILE_NAME = "handover.json"
MAX_BYTES = 64 * 1024
MAX_FILES = 64
TIME_LIMIT = 3.0


class Listener:
    """Accepts hand-overs until :meth:`close`; ``on_files(paths)`` is called
    from the listening thread."""

    def __init__(self, data_dir: Any, on_files: Callable[[list], Any]) -> None:
        self.path = Path(data_dir) / FILE_NAME
        self._on_files = on_files
        self._token = secrets.token_hex(16)
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._socket.bind(("127.0.0.1", 0))
        self._socket.listen(4)
        self.port = self._socket.getsockname()[1]
        self._closed = False
        self._write()
        self._thread = threading.Thread(target=self._serve, name="cendat-handover", daemon=True)
        self._thread.start()

    def _write(self) -> None:
        data = json.dumps({"port": self.port, "token": self._token}).encode("utf-8")
        tmp = self.path.with_name(f".{FILE_NAME}.{secrets.token_hex(4)}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
        os.replace(tmp, self.path)

    def _serve(self) -> None:
        while not self._closed:
            try:
                conn, _addr = self._socket.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(TIME_LIMIT)
                try:
                    files = self._read(conn)
                except (OSError, ValueError) as exc:
                    log.info("a hand-over was refused: %s", type(exc).__name__)
                    continue
                if files is not None:
                    try:
                        self._on_files(files)
                    except Exception:  # noqa: BLE001 - logged; the listener goes on
                        log.exception("handing files on failed")

    def _read(self, conn: socket.socket) -> Optional[list]:
        chunks, size = [], 0
        while True:
            chunk = conn.recv(65536)
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_BYTES:
                raise ValueError("too large")
            chunks.append(chunk)
        document = json.loads(b"".join(chunks).decode("utf-8"))
        token = document.get("token") if isinstance(document, dict) else None
        if not isinstance(token, str) or not hmac.compare_digest(token, self._token):
            raise ValueError("wrong token")
        files = document.get("files", [])
        if not isinstance(files, list) or len(files) > MAX_FILES or not all(isinstance(f, str) for f in files):
            raise ValueError("not a list of paths")
        conn.sendall(b"ok")
        return files

    def close(self) -> None:
        self._closed = True
        try:
            self._socket.close()
        except OSError:
            pass
        try:
            self.path.unlink()
        except OSError:
            pass


def send(data_dir: Any, files: list, timeout: float = TIME_LIMIT) -> bool:
    """Hand ``files`` (absolute paths) to the running app; whether it took
    them."""
    path = Path(data_dir) / FILE_NAME
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        port, token = int(document["port"]), str(document["token"])
    except (OSError, ValueError, KeyError, TypeError):
        return False
    payload = json.dumps({"token": token, "files": [os.path.abspath(f) for f in files[:MAX_FILES]]}).encode("utf-8")
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as conn:
            conn.sendall(payload)
            conn.shutdown(socket.SHUT_WR)
            return conn.recv(16) == b"ok"
    except OSError:
        return False
