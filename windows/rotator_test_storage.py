"""Allocation and validation of filesystem-only test fixtures (no application imports).

This guards accidental configuration mistakes. It is not a sandbox for untrusted
code or for a process modifying the filesystem concurrently.
"""
import os
import re
import secrets
import stat
import tempfile
from pathlib import Path


class UnsafeTestStore(ValueError):
    """The requested store could not be verified as a dedicated test fixture."""


_MARK = ".rotator-test-store"
_BAD = "test store is not a verified disposable directory separate from the ordinary seat store"


def _directory(value, *, allow_missing_leaf=False):
    if not value or not Path(value).is_absolute():
        raise UnsafeTestStore(_BAD)
    p = Path(value)
    # Only the ordinary store's final component may not exist on a clean runner.
    # lstat distinguishes an absent entry from a present but broken link.
    try:
        p.lstat()
    except FileNotFoundError:
        if allow_missing_leaf:
            parent = p.parent.resolve(strict=True)
            if parent.is_dir():
                return parent / p.name, None
        raise
    p = p.resolve(strict=True)
    st = p.stat()
    if not stat.S_ISDIR(st.st_mode) or not st.st_ino:
        raise UnsafeTestStore(_BAD)
    return p, st


def _within(path, path_st, boundary, boundary_st):
    if path == boundary or boundary in path.parents:
        return True
    if boundary_st is None:
        return False
    # Also compare filesystem identities, not only path spellings.
    return (path_st is not None and os.path.samestat(path_st, boundary_st)) or any(
        os.path.samestat(parent.stat(), boundary_st) for parent in path.parents
    )


def _separate(root, root_st, ordinary, ordinary_st):
    if _within(root, root_st, ordinary, ordinary_st) or _within(ordinary, ordinary_st, root, root_st):
        raise UnsafeTestStore(_BAD)


def _stamp(run_id, root_st):
    return f"{run_id}:{root_st.st_dev}:{root_st.st_ino}\n".encode("ascii")


def _temp_parent():
    # Do not ask tempfile to probe arbitrary candidate paths by writing first.
    # Explicitly check that the parent is outside the store before allocating.
    for name in ("TMPDIR", "TEMP", "TMP"):
        if os.environ.get(name):
            return os.environ[name]
    if os.name == "posix":
        return "/tmp"
    raise UnsafeTestStore(_BAD)


def new_test_store(ordinary_root, *, parent=None):
    """Mint an empty private temp store for this run; caller owns its lifecycle."""
    try:
        ordinary, ordinary_st = _directory(ordinary_root, allow_missing_leaf=True)
        tmp, tmp_st = _directory(_temp_parent() if parent is None else parent)
        if _within(tmp, tmp_st, ordinary, ordinary_st):
            raise UnsafeTestStore(_BAD)
        root = Path(tempfile.mkdtemp(prefix="crp-test-", dir=tmp))
        root, root_st = _directory(root)
        _separate(root, root_st, ordinary, ordinary_st)
        run_id = secrets.token_hex(16)
        with (root / _MARK).open("xb") as marker:
            marker.write(_stamp(run_id, root_st))
        return str(root), run_id
    except (OSError, RuntimeError, ValueError):
        raise UnsafeTestStore(_BAD) from None


def verified_test_store(candidate, ordinary_root, run_id):
    """Return a canonical fixture path or refuse *before* any store is opened."""
    try:
        if not isinstance(run_id, str) or not re.fullmatch(r"[0-9a-f]{32}", run_id):
            raise UnsafeTestStore(_BAD)
        ordinary, ordinary_st = _directory(ordinary_root, allow_missing_leaf=True)
        root, root_st = _directory(candidate)
        _separate(root, root_st, ordinary, ordinary_st)
        # A copied marker belongs to its original directory, not to the copy.
        expected = _stamp(run_id, root_st)
        marker = root / _MARK
        st = marker.lstat()
        if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size != len(expected)
                or getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
            raise UnsafeTestStore(_BAD)
        with marker.open("rb") as f:
            if not secrets.compare_digest(f.read(len(expected) + 1), expected):
                raise UnsafeTestStore(_BAD)
        return str(root)
    except (OSError, RuntimeError, ValueError):
        raise UnsafeTestStore(_BAD) from None
