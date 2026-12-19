import time

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtWidgets import QApplication  # noqa: E402

from cendat_gui.fetch import FetchJob  # noqa: E402
from cendat_gui.window import MainWindow, apply_dark_theme  # noqa: E402

from .conftest import wait_until  # noqa: E402


@pytest.fixture(scope="module")
def app():
    app = QApplication.instance() or QApplication(["cendat-test"])
    apply_dark_theme(app)
    return app


@pytest.fixture
def make_window(app, memory_keychain, tmp_path):
    windows = []

    def factory(url):
        keychain, _ = memory_keychain
        window = MainWindow(
            make_job=lambda: FetchJob(url),
            keychain=keychain,
            ask_save_path=lambda: str(tmp_path / "chosen.csv"),
        )
        windows.append(window)
        return window

    yield factory
    for window in windows:
        window.close()
        wait_until(lambda w=window: w.running_threads() == 0, 10, app)
        window.deleteLater()
    app.processEvents()


def test_constructs_with_wired_buttons(make_window, server):
    window = make_window(f"{server}/catalog")
    names = {b.objectName() for b in window.buttons()}
    assert names == {"fetchButton", "cancelButton", "storeButton", "readButton", "deleteButton", "exportButton"}
    for button in window.buttons():
        assert button.receivers("2clicked(bool)") + button.receivers("2clicked()") >= 1, button.objectName()
    assert "Python" in window.version_label.text()
    assert "TLS verification on" in window.tls_label.text()


def test_fetch_shows_dataset_count(app, make_window, server):
    window = make_window(f"{server}/catalog")
    window.fetch_button.click()
    assert wait_until(lambda: "datasets" in window.fetch_status.text(), 10, app), window.fetch_status.text()
    assert window.fetch_status.text().startswith("7 datasets")
    assert window.fetch_button.isEnabled()


def test_cancel_releases_the_window_at_once(app, make_window, server, monkeypatch):
    from cendat_gui import fetch

    monkeypatch.setattr(fetch, "_free_socket", lambda sock: None)  # as on Windows
    window = make_window(f"{server}/stall")
    window.fetch_button.click()
    assert window.cancel_button.isEnabled()
    window.cancel_button.click()
    assert window.fetch_status.text() == "Cancelled."
    assert window.fetch_button.isEnabled()
    assert not window.cancel_button.isEnabled()
    assert wait_until(lambda: window.running_threads() == 0, 5, app)


def _key_idle(app, window):
    assert wait_until(lambda: not window.key_busy(), 5, app)


def test_key_buttons_never_show_the_secret(app, make_window, server):
    window = make_window(f"{server}/catalog")
    _key_idle(app, window)
    assert window.key_status.text().startswith("Keychain:")
    window.key_input.setText("my-secret-key")
    window.store_button.click()
    assert window.key_input.text() == ""
    _key_idle(app, window)
    assert "13 characters" in window.key_status.text()
    window.read_button.click()
    _key_idle(app, window)
    assert "13 characters" in window.key_status.text()
    assert "my-secret" not in window.key_status.text()
    window.delete_button.click()
    _key_idle(app, window)
    assert window.key_status.text() == "Deleted."


def test_a_keychain_that_does_not_answer_never_blocks_the_window(app, blocking_keychain, tmp_path, server):
    keychain, backend = blocking_keychain
    window = MainWindow(make_job=lambda: FetchJob(f"{server}/catalog"), keychain=keychain)
    try:
        # Construction did not wait for the keychain.
        assert window.key_status.text() == "Checking the keychain…"
        _key_idle(app, window)
        backend.gate.clear()
        window.key_input.setText("abc")
        t0 = time.monotonic()
        window.store_button.click()
        assert time.monotonic() - t0 < 0.2  # the click returned at once
        assert not window.store_button.isEnabled()
        _key_idle(app, window)
        assert "did not answer" in window.key_status.text()
        assert window.store_button.isEnabled()
    finally:
        backend.gate.set()
        window.close()
        window.deleteLater()
        app.processEvents()


def test_export_button_writes_the_file(app, make_window, server, tmp_path):
    window = make_window(f"{server}/catalog")
    window.export_button.click()
    assert (tmp_path / "chosen.csv").is_file()
    assert "Wrote" in window.export_status.text()
