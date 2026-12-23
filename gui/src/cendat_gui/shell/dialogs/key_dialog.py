"""The key dialog. Qt.

Opened by the first Run without a key, and from the toolbar. A masked
field, a link to the Census Bureau's key request page, and where to keep
the key: "Remember in the system keychain" (the default) or "This session
only". The key provider checks the key with its one small request before
it keeps it, on its own thread (the dialog shows that it is busy, and
Cancel closes it at once); a refused key, and a keychain that cannot be
used, each say so plainly, the latter with the offer to use the key for
this session only.

The key's text leaves the field as soon as the provider has taken it: the
field is cleared then, and the key never appears in a widget again. Once
the provider holds the key the engine is given it, as a job.
"""

from __future__ import annotations

from typing import Any, Callable, Optional

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QButtonGroup, QDialog, QLineEdit, QRadioButton, QWidget

from cendat.engine import CancelToken

from ...jobs import Outcome, Owner
from ...store.key import KEYCHAIN, SESSION
from ...theme.tokens import METRICS
from ..widgets import Notice, box, button, label

#: Where the Census Bureau hands out keys.
KEY_REQUEST_URL = "https://api.census.gov/data/key_signup.html"


class KeyDialog(QDialog):
    """``on_ready()`` is called once the engine has the key (the run that
    asked for it can start)."""

    def __init__(self, ctx: Any, parent: Optional[QWidget] = None, *, on_ready: Optional[Callable[[], Any]] = None,
                 reason: Optional[str] = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self._on_ready = on_ready
        self.owner = Owner("key dialog")
        self.busy = False
        self.last_outcome: Any = None
        #: Cancelled when the dialog closes: the provider then keeps nothing.
        self.token = CancelToken()
        self.future: Any = None
        self.setObjectName("keyDialog")
        self.setWindowTitle("Census API key")
        self.setModal(True)
        self.setMinimumWidth(METRICS["dialog_width"])
        col = box("v", margin="pad_wide", spacing="pad", parent=self)
        col.addWidget(label("Census API key", heading="2"))
        intro = reason or "Data requests need a free key from the Census Bureau. Browsing works without one."
        col.addWidget(label(intro, wrap=True, muted=True, name="keyIntro"))
        self.field = QLineEdit()
        self.field.setObjectName("keyField")
        self.field.setEchoMode(QLineEdit.EchoMode.Password)
        self.field.setPlaceholderText("Paste your key")
        self.field.textChanged.connect(lambda _text: self._update())
        col.addWidget(self.field)
        self.link = label(f'No key yet? <a href="{KEY_REQUEST_URL}">Request one from the Census Bureau</a> '
                          "(it arrives by email).", name="keyLink", small=True)
        # The app's only link: rich text built from the app's own constant;
        # the link opens through open_link, never by itself.
        self.link.setTextFormat(Qt.TextFormat.RichText)
        self.link.setOpenExternalLinks(False)
        self.link.setTextInteractionFlags(Qt.TextInteractionFlag.LinksAccessibleByMouse
                                          | Qt.TextInteractionFlag.LinksAccessibleByKeyboard)
        self.link.linkActivated.connect(self.open_link)
        col.addWidget(self.link)
        self.remember = QRadioButton("Remember in the system keychain")
        self.remember.setObjectName("rememberKey")
        self.session_only = QRadioButton("This session only (forgotten when the app closes)")
        self.session_only.setObjectName("sessionOnly")
        self.remember.setChecked(True)
        group = QButtonGroup(self)
        group.addButton(self.remember)
        group.addButton(self.session_only)
        col.addWidget(self.remember)
        col.addWidget(self.session_only)
        self.notice = Notice("keyNotice")
        col.addWidget(self.notice)
        self.use_session = self.notice.add_button(button("Use for this session only", name="useForSession"))
        self.use_session.clicked.connect(self.keep_for_session)
        self.use_session.hide()
        self.status = label("", name="keyStatus", small=True, muted=True)
        col.addWidget(self.status)
        actions = box("h", spacing="gap")
        actions.addStretch(1)
        self.cancel_button = button("Cancel", name="keyCancel")
        self.save_button = button("Check and save", name="keySave", role="primary")
        self.cancel_button.clicked.connect(self.reject)
        self.save_button.clicked.connect(self.submit)
        actions.addWidget(self.cancel_button)
        actions.addWidget(self.save_button)
        col.addLayout(actions)
        where = ctx.keys.where
        if where == KEYCHAIN:
            self.status.setText("A key is stored in the system keychain. Entering a new one replaces it.")
        elif where == SESSION:
            self.status.setText("A key is held for this session only. Entering a new one replaces it.")
        self._update()

    # -- links ---------------------------------------------------------------------

    @staticmethod
    def open_link(url: str) -> None:  # pragma: no cover - opens the system's browser; not run in tests
        QDesktopServices.openUrl(QUrl(url))

    # -- state ---------------------------------------------------------------------

    def _update(self) -> None:
        busy = self.busy
        self.field.setEnabled(not busy)
        self.remember.setEnabled(not busy)
        self.session_only.setEnabled(not busy)
        self.save_button.setEnabled(not busy and bool(self.field.text().strip()))
        self.save_button.setText("Checking…" if busy else "Check and save")

    def _say(self, text: Optional[str], kind: str = "info", offer_session: bool = False) -> None:
        self.notice.say(text, kind)
        self.use_session.setVisible(offer_session)

    # -- actions ---------------------------------------------------------------------

    def submit(self) -> None:
        """Hand the key to the provider and clear the field at once."""
        text = self.field.text()
        if not text.strip() or self.busy:
            return
        remember = self.remember.isChecked()
        self.token = CancelToken()
        future = self.ctx.keys.set_key(text, remember=remember, cancel=self.token)
        self.future = future
        self.field.clear()
        del text
        self.busy = True
        self._say(None)
        self.status.setText("Checking the key with one small request…")
        self._update()
        self.ctx.jobs.watch("check key", future, self._checked, owner=self.owner)

    def _checked(self, outcome: Outcome) -> None:
        self.busy = False
        self._update()
        if outcome.error is not None:
            self.status.setText("")
            self._say("The key could not be checked. Try again.", "bad")
            return
        result = outcome.value
        self.last_outcome = result
        if result.ok:
            self.status.setText(result.message)
            self._give_engine()
            return
        self.status.setText("")
        kind = "warn" if result.kind.startswith("keychain") else "bad"
        self._say(result.message, kind, offer_session=result.session_only and result.kind.startswith("keychain"))

    def keep_for_session(self) -> None:
        """The key was checked, and the keychain could not keep it: hold it
        in memory for this session (no keychain call; nothing is written)."""
        result = self.ctx.keys.keep_for_session()
        self.last_outcome = result
        if result.ok:
            self._say(None)
            self.status.setText(result.message)
            self._give_engine()
        else:
            self._say(result.message, "bad")

    def _give_engine(self) -> None:
        self.busy = True
        self._update()
        self.save_button.setText("Saving…")
        self.ctx.apply_key(self._given, owner=self.owner)

    def _given(self, outcome: Outcome) -> None:
        self.busy = False
        if outcome.error is not None:
            self._update()
            self._say("The key was kept, but the engine could not take it. Close the app and start it again.", "bad")
            return
        self.accept()
        if self._on_ready is not None:
            self._on_ready()

    def done(self, result: int) -> None:  # noqa: N802 - Qt's name
        if result != QDialog.DialogCode.Accepted:
            self.token.cancel()  # a check or store still under way keeps nothing
        self.owner.close()
        self.field.clear()
        super().done(result)
