"""The main window. It only wires the plain modules to widgets."""

from __future__ import annotations

import threading
from collections.abc import Callable

from PySide6.QtCore import QObject, Qt, QThread, Signal, Slot
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from . import APP_NAME, info
from .export import write_sample
from .fetch import FetchCancelled, FetchJob, ca_bundle_path
from .keychain import Keychain, KeychainTimedOut, mask


def apply_dark_theme(app: QApplication) -> None:
    app.setStyle("Fusion")
    p = QPalette()
    base, window, text = QColor(24, 26, 31), QColor(32, 35, 41), QColor(225, 228, 232)
    accent, muted = QColor(74, 144, 226), QColor(130, 136, 145)
    for role, color in (
        (QPalette.ColorRole.Window, window),
        (QPalette.ColorRole.WindowText, text),
        (QPalette.ColorRole.Base, base),
        (QPalette.ColorRole.AlternateBase, window),
        (QPalette.ColorRole.ToolTipBase, base),
        (QPalette.ColorRole.ToolTipText, text),
        (QPalette.ColorRole.Text, text),
        (QPalette.ColorRole.Button, QColor(44, 48, 56)),
        (QPalette.ColorRole.ButtonText, text),
        (QPalette.ColorRole.Highlight, accent),
        (QPalette.ColorRole.HighlightedText, QColor(255, 255, 255)),
        (QPalette.ColorRole.PlaceholderText, muted),
        (QPalette.ColorRole.Link, accent),
    ):
        p.setColor(role, color)
    for role in (QPalette.ColorRole.Text, QPalette.ColorRole.ButtonText, QPalette.ColorRole.WindowText):
        p.setColor(QPalette.ColorGroup.Disabled, role, muted)
    app.setPalette(p)


class FetchWorker(QObject):
    """Runs one FetchJob on a QThread and reports back through signals.

    Every signal carries the fetch's generation number so the window can
    ignore a job it has already cancelled.
    """

    progress = Signal(int, float, float)  # generation, received, total (-1 when unknown)
    succeeded = Signal(int, object)
    failed = Signal(int, str, str)
    cancelled = Signal(int)
    done = Signal()

    def __init__(self, job: FetchJob, generation: int) -> None:
        super().__init__()
        self.job = job
        self.generation = generation

    @Slot()
    def run(self) -> None:
        gen = self.generation
        try:
            result = self.job.run(
                lambda got, total: self.progress.emit(gen, float(got), -1.0 if total is None else float(total))
            )
        except FetchCancelled:
            self.cancelled.emit(gen)
        except Exception as exc:  # noqa: BLE001 - every failure is shown to the user
            self.failed.emit(gen, type(exc).__name__, str(exc))
        else:
            self.succeeded.emit(gen, result)
        finally:
            self.done.emit()


class _KeyBridge(QObject):
    """Carries a keychain task's result from its thread to the GUI thread."""

    done = Signal(int, str, bool)  # token, text, enable the key buttons


class MainWindow(QMainWindow):
    def __init__(
        self,
        *,
        make_job: Callable[[], FetchJob] = FetchJob,
        keychain: Keychain | None = None,
        ask_save_path: Callable[[], str] | None = None,
    ) -> None:
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.resize(720, 460)
        self._make_job = make_job
        self._keychain = keychain or Keychain()
        self._ask_save_path = ask_save_path or self._save_dialog
        self._job: FetchJob | None = None
        self._generation = 0
        self._threads: list[tuple[QThread, FetchWorker]] = []
        self._key_bridge = _KeyBridge(self)
        self._key_bridge.done.connect(self._on_key_done)
        self._key_token = 0
        self._key_busy = False

        central = QWidget()
        layout = QVBoxLayout(central)
        layout.addWidget(self._build_fetch())
        layout.addWidget(self._build_key())
        layout.addWidget(self._build_export())
        layout.addStretch(1)
        self.version_label = QLabel(info.summary_line())
        self.version_label.setObjectName("versionLabel")
        self.version_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.version_label)
        self.setCentralWidget(central)

    # -- construction -------------------------------------------------------

    def _build_fetch(self) -> QGroupBox:
        box = QGroupBox("Census API catalog")
        col = QVBoxLayout(box)
        row = QHBoxLayout()
        self.fetch_button = QPushButton("Fetch catalog")
        self.fetch_button.setObjectName("fetchButton")
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setObjectName("cancelButton")
        self.cancel_button.setEnabled(False)
        self.progress = QProgressBar()
        self.progress.setObjectName("fetchProgress")
        self.progress.setVisible(False)
        row.addWidget(self.fetch_button)
        row.addWidget(self.cancel_button)
        row.addWidget(self.progress, 1)
        col.addLayout(row)
        self.fetch_status = QLabel("Not fetched yet.")
        self.fetch_status.setObjectName("fetchStatus")
        col.addWidget(self.fetch_status)
        self.tls_label = QLabel(f"TLS verification on · certificate bundle: {ca_bundle_path()}")
        self.tls_label.setObjectName("tlsLabel")
        self.tls_label.setWordWrap(True)
        self.tls_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        col.addWidget(self.tls_label)
        self.fetch_button.clicked.connect(self.start_fetch)
        self.cancel_button.clicked.connect(self.cancel_fetch)
        return box

    def _build_key(self) -> QGroupBox:
        box = QGroupBox("API key (system keychain)")
        col = QVBoxLayout(box)
        row = QHBoxLayout()
        self.key_input = QLineEdit()
        self.key_input.setObjectName("keyInput")
        self.key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.key_input.setPlaceholderText("Paste a key to store")
        self.store_button = QPushButton("Store")
        self.store_button.setObjectName("storeButton")
        self.read_button = QPushButton("Read back")
        self.read_button.setObjectName("readButton")
        self.delete_button = QPushButton("Delete")
        self.delete_button.setObjectName("deleteButton")
        row.addWidget(self.key_input, 1)
        for button in (self.store_button, self.read_button, self.delete_button):
            row.addWidget(button)
        col.addLayout(row)
        self.key_status = QLabel("")
        self.key_status.setObjectName("keyStatus")
        self.key_status.setWordWrap(True)
        col.addWidget(self.key_status)
        self.store_button.clicked.connect(self.store_key)
        self.read_button.clicked.connect(self.read_key)
        self.delete_button.clicked.connect(self.delete_key)
        self._run_key_task(self._describe_keychain, "Checking the keychain…")
        return box

    def _build_export(self) -> QGroupBox:
        box = QGroupBox("Export")
        row = QHBoxLayout(box)
        self.export_button = QPushButton("Export sample CSV…")
        self.export_button.setObjectName("exportButton")
        self.export_status = QLabel("")
        self.export_status.setObjectName("exportStatus")
        self.export_status.setWordWrap(True)
        row.addWidget(self.export_button)
        row.addWidget(self.export_status, 1)
        self.export_button.clicked.connect(self.export_csv)
        return box

    def buttons(self) -> list[QPushButton]:
        return [
            self.fetch_button,
            self.cancel_button,
            self.store_button,
            self.read_button,
            self.delete_button,
            self.export_button,
        ]

    # -- fetch ----------------------------------------------------------------

    @Slot()
    def start_fetch(self) -> None:
        if self._job is not None:
            return
        self._generation += 1
        generation = self._generation
        job = self._make_job()
        self._job = job
        worker = FetchWorker(job, generation)
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        # Bound slots of this window, so delivery is queued to the GUI thread.
        worker.progress.connect(self._on_progress)
        worker.succeeded.connect(self._on_success)
        worker.failed.connect(self._on_failure)
        worker.cancelled.connect(self._on_cancelled)
        worker.done.connect(thread.quit)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(self._reap_threads)
        # Hold both wrappers until the thread has finished.
        self._threads.append((thread, worker))

        self.fetch_button.setEnabled(False)
        self.cancel_button.setEnabled(True)
        self.progress.setRange(0, 0)
        self.progress.setVisible(True)
        self.fetch_status.setText("Fetching…")
        thread.start()

    @Slot()
    def cancel_fetch(self) -> None:
        job, self._job = self._job, None
        if job is None:
            return
        job.cancel()
        # The UI is released at once; late signals from the old job are ignored.
        self._generation += 1
        self._finish_ui("Cancelled.")

    def _current(self, generation: int) -> bool:
        return generation == self._generation

    @Slot(int, float, float)
    def _on_progress(self, generation: int, got: float, total: float) -> None:
        if not self._current(generation):
            return
        if total > 0:
            self.progress.setRange(0, 1000)
            self.progress.setValue(min(1000, int(1000 * got / total)))
        self.fetch_status.setText(f"Fetching… {got / 1_000_000:.1f} MB")

    @Slot(int, object)
    def _on_success(self, generation: int, result) -> None:
        if not self._current(generation):
            return
        self._job = None
        self._finish_ui(
            f"{result.dataset_count:,} datasets "
            f"({result.bytes_received / 1_000_000:.1f} MB in {result.seconds:.1f} s)."
        )

    @Slot(int, str, str)
    def _on_failure(self, generation: int, kind: str, message: str) -> None:
        if not self._current(generation):
            return
        self._job = None
        self._finish_ui(f"Failed: {kind}: {message}")

    @Slot(int)
    def _on_cancelled(self, generation: int) -> None:
        if not self._current(generation):
            return
        self._job = None
        self._finish_ui("Cancelled.")

    def _finish_ui(self, text: str) -> None:
        self.fetch_status.setText(text)
        self.progress.setVisible(False)
        self.fetch_button.setEnabled(True)
        self.cancel_button.setEnabled(False)

    @Slot()
    def _reap_threads(self) -> None:
        for pair in list(self._threads):
            thread = pair[0]
            if thread.isFinished():
                self._threads.remove(pair)
                thread.deleteLater()

    def running_threads(self) -> int:
        return sum(1 for thread, _ in self._threads if thread.isRunning())

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if self._job is not None:
            self._job.cancel()
        for thread, _ in list(self._threads):
            thread.quit()
            thread.wait(3000)  # run() returns promptly after cancel()
        super().closeEvent(event)

    # -- key ------------------------------------------------------------------

    # Keychain calls never run on the GUI thread: a keychain can wait for a
    # prompt (for example an unlock dialog) for as long as it likes. Each call
    # runs on a daemon thread, is bounded by the keychain's time limit, and
    # posts its text back through _KeyBridge.

    def key_busy(self) -> bool:
        return self._key_busy

    def _key_buttons(self) -> tuple[QPushButton, ...]:
        return (self.store_button, self.read_button, self.delete_button)

    def _run_key_task(self, action: Callable[[], tuple[str, bool]], waiting: str) -> None:
        if self._key_busy:
            return
        self._key_busy = True
        self._key_token += 1
        token = self._key_token
        for button in self._key_buttons():
            button.setEnabled(False)
        self.key_status.setText(waiting)
        bridge = self._key_bridge
        limit = self._keychain.time_limit

        def work() -> None:
            try:
                text, enable = action()
            except KeychainTimedOut:
                text, enable = (
                    f"The keychain did not answer within {limit:g} s, so nothing was changed. "
                    "It may be locked or waiting for a prompt; try again.",
                    True,
                )
            except Exception as exc:  # noqa: BLE001 - shown to the user
                text, enable = f"{type(exc).__name__}: {exc}", True
            try:
                bridge.done.emit(token, text, enable)
            except RuntimeError:  # the window is gone
                pass

        threading.Thread(target=work, name="cendat-keychain-task", daemon=True).start()

    @Slot(int, str, bool)
    def _on_key_done(self, token: int, text: str, enable: bool) -> None:
        if token != self._key_token:
            return
        self._key_busy = False
        self.key_status.setText(text)
        for button in self._key_buttons():
            button.setEnabled(enable)

    def _describe_keychain(self) -> tuple[str, bool]:
        status = self._keychain.status()
        if status.timed_out:
            raise KeychainTimedOut(status.reason)
        if status.usable:
            return f"Keychain: {status.name}", True
        return f"No usable keychain: {status.reason}", False

    @Slot()
    def store_key(self) -> None:
        secret = self.key_input.text().strip()
        self.key_input.clear()
        if not secret:
            self.key_status.setText("Nothing to store.")
            return

        def act() -> tuple[str, bool]:
            self._keychain.store(secret)
            return f"Stored: {mask(secret)}", True

        self._run_key_task(act, "Storing…")

    @Slot()
    def read_key(self) -> None:
        self._run_key_task(lambda: (f"Read back: {mask(self._keychain.read())}", True), "Reading…")

    @Slot()
    def delete_key(self) -> None:
        self._run_key_task(
            lambda: ("Deleted." if self._keychain.delete() else "Nothing was stored.", True), "Deleting…"
        )

    # -- export ---------------------------------------------------------------

    def _save_dialog(self) -> str:
        path, _ = QFileDialog.getSaveFileName(self, "Export sample CSV", "cendat-sample.csv", "CSV files (*.csv)")
        return path

    @Slot()
    def export_csv(self) -> None:
        path = self._ask_save_path()
        if not path:
            return
        try:
            written = write_sample(path)
        except Exception as exc:  # noqa: BLE001
            self.export_status.setText(f"Export failed: {type(exc).__name__}: {exc}")
        else:
            self.export_status.setText(f"Wrote {written}")
