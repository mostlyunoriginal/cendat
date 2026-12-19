"""The contract package needs Python 3.11 or later.

On older Pythons nothing in this directory is collected: the package's files
parse there but use dataclass options that only 3.10 and 3.11 added.
"""

import sys

if sys.version_info < (3, 11):
    collect_ignore_glob = ["*.py"]
