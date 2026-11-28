"""A marker on every file this app moved to a pool.

The database's ``promoted`` table says which files were moved to a pool, but
a database row can be lost or wrongly dropped. So the file itself carries the
record, as an extended attribute. It stays with the file through renames and
restarts, and the table can be rebuilt from it at any time.
"""

from __future__ import annotations

import errno
import json
import logging
import os

log = logging.getLogger(__name__)

MARKER = "user.cachepuller"
_UNSUPPORTED = (errno.ENOTSUP, errno.EOPNOTSUPP, errno.EPERM, errno.EACCES, errno.EROFS)


def make_marker(origin_disk: str, at: float) -> bytes:
    return json.dumps({"v": 1, "origin": origin_disk, "at": round(at)}, separators=(",", ":")).encode()


def read_marker(path: str) -> dict | None:
    """The marker on ``path``, or None if it has none (or can't be read)."""
    try:
        raw = os.getxattr(path, MARKER, follow_symlinks=False)
    except OSError:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def write_marker(path: str, origin_disk: str, at: float) -> bool:
    """Mark ``path`` as moved here by this app. False if the filesystem can't."""
    try:
        os.setxattr(path, MARKER, make_marker(origin_disk, at), follow_symlinks=False)
        return True
    except OSError as exc:
        if exc.errno not in _UNSUPPORTED and exc.errno != errno.ENOENT:
            log.debug("cannot mark %s: %s", path, exc)
        return False


def remove_marker(path: str) -> None:
    try:
        os.removexattr(path, MARKER, follow_symlinks=False)
    except OSError:
        pass
