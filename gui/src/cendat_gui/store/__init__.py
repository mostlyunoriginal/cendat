"""What the app keeps on disk, and the key. No Qt imports anywhere here.

* :mod:`.paths`: where the app's data directory is, by platform.
* :mod:`.atomic`: writing a file or replacing a folder so that a crash at
  any step leaves the old version or the new one, whole.
* :mod:`.jsonfile`: reading the app's own JSON files as files from a
  stranger (a size limit before parsing, types and ranges checked, unknown
  members ignored, an unknown ``schema`` refused with a message a user can
  act on); every problem is a :class:`StoreError`.
* :mod:`.guard`: the check that no API key goes into anything written.
* :mod:`.session`, :mod:`.library`, :mod:`.recents`, :mod:`.settings`,
  :mod:`.querydoc`: the formats.
* :mod:`.instance`: the lock that makes one process the owner of the
  session and the library.
* :mod:`.key`: :class:`~.key.CredentialProvider`, the only code that
  touches the stored key.
"""

from __future__ import annotations

from .jsonfile import StoreError

__all__ = ["StoreError"]
