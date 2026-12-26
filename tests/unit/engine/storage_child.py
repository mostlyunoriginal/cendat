"""A process that keeps rows on disk, for the tests of what another leaves:

    python -m tests.unit.engine.storage_child FOLDER MEBIBYTES
    python storage_child.py FOLDER MEBIBYTES

It writes that much, says ``ready`` and the name of its folder, and waits to be
killed."""

import sys
import time
from pathlib import Path


def main(root, mebibytes):
    from cendat.engine import store as S
    from cendat.engine.storage import RowStorage

    storage = RowStorage(root)
    storage.acquire()
    loan = storage.lend()
    text = "r" * (1 << 20)
    for _ in range(int(mebibytes)):
        loan.write([S.TextColumn.encode([text])], 1)
    loan.commit()
    print("ready", storage.folder.name, storage.bytes_kept, flush=True)
    time.sleep(600)


if __name__ == "__main__":
    main(Path(sys.argv[1]), sys.argv[2])
