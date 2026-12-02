"""Small file helpers shared by the procedures core (Qt-free, stdlib only).

Every file this package writes on its own (the trust record, the per-machine run
log, copied templates, run assets) goes through ``atomic_write``: a unique
``*.tmp`` sibling (ignored by the managed project ``.gitignore``, so a crash never
commits a half file), flushed and fsynced, then ``os.replace``-d over the target.
A reader therefore sees the old or the new file, never a torn one.
"""

from __future__ import annotations

import hashlib
import os
import uuid


def atomic_write(path: str, data: "bytes | str") -> None:
    """Write ``data`` (bytes, or text as UTF-8) to ``path`` atomically, creating the
    parent folder. The temporary sibling is removed when the write fails."""
    if isinstance(data, str):
        data = data.encode("utf-8")
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(tmp, "xb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str) -> str:
    """Hex sha256 of the file's bytes. Raises OSError when it cannot be read."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def file_stamp(path: str) -> "tuple[int, int] | None":
    """``(mtime_ns, size)`` of ``path``, or None when it is missing — the cheap
    change test the runner uses to reload an edited procedure before its next run
    (the sha decides trust; the stamp only decides whether to look again)."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)
