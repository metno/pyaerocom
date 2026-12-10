"""Shared bucket filesystems that are closed cleanly at interpreter exit.

``bucket_access.get_bucket_filesystem`` makes a new filesystem, and so a new HTTP session, on
every call, and zarr makes another asynchronous copy for each store. Nothing closes them, so
aiohttp prints "Unclosed client session" once they are garbage collected. The helpers here reuse
filesystems and close all their sessions at exit. They are kept open until then, because lazily
loaded zarr data still needs them.
"""

from __future__ import annotations

# pylint: disable=protected-access
import asyncio
import atexit
import logging
from typing import Any

import xarray as xr
from zarr.storage import FsspecStore

from pyaerocom.io import bucket_access

logger = logging.getLogger(__name__)

#: Seconds to wait for a session to close at exit (s3fs itself only waits 0.1).
CLOSE_TIMEOUT_SECONDS = 10

_FILESYSTEMS: dict[tuple[str, bool, str], Any] = {}
_STORE_FILESYSTEMS: list[Any] = []


def get_shared_filesystem(source: str, public: bool = False) -> Any:
    """Get a bucket filesystem, reusing the one made for the same bucket and options.

    Args:
        source: Store path with or without ``s3://``. Options set by ``bucket_access`` for
            this exact path are applied, as in ``get_bucket_filesystem``.
        public: Use anonymous access.

    Returns:
        The s3fs filesystem, which is closed at exit.
    """
    path = str(source).removeprefix("s3://").rstrip("/")
    options = repr(sorted(bucket_access._ACCESS.get().get(path, {}).items()))  # noqa: SLF001
    key = (path.split("/")[0], public, options)
    if key not in _FILESYSTEMS:
        _FILESYSTEMS[key] = bucket_access.get_bucket_filesystem(source, public=public)
    return _FILESYSTEMS[key]


def open_zarr_shared(fs: Any, path: str, **kwargs: Any) -> xr.Dataset:
    """Open a zarr store with ``xr.open_zarr``, keeping track of the filesystem copy zarr makes.

    Args:
        fs: Filesystem from ``get_shared_filesystem``.
        path: ``bucket/key`` of the store.
        **kwargs: Passed on to ``xr.open_zarr``.

    Returns:
        The lazily loaded dataset.
    """
    store = FsspecStore.from_mapper(fs.get_mapper(path), read_only=True)
    _STORE_FILESYSTEMS.append(store.fs)
    return xr.open_zarr(store, **kwargs)


def _close_filesystem(fs: Any) -> None:
    """Close the aiohttp session of ``fs`` on the event loop that owns it.

    zarr and fsspec may run sessions on different loops, and awaiting the close from another
    loop fails with "attached to a different loop", so the close is scheduled on the loop of
    the session itself.
    """
    http_session = getattr(getattr(fs._s3, "_endpoint", None), "http_session", None)  # noqa: SLF001
    # Depending on the aiobotocore version, the sessions are kept in "_sessions" (a dict, possibly
    # None before use) or "_session" (a single session)
    sessions = list((getattr(http_session, "_sessions", None) or {}).values())
    sessions.append(getattr(http_session, "_session", None))
    for session in sessions:
        if session is None or session.closed:
            continue
        loop = session._loop  # noqa: SLF001
        if loop.is_running():
            asyncio.run_coroutine_threadsafe(session.close(), loop).result(CLOSE_TIMEOUT_SECONDS)
        else:
            loop.run_until_complete(session.close())


def close_filesystems() -> None:
    """Close the HTTP sessions of all shared filesystems (also registered to run at exit)."""
    filesystems = list(_FILESYSTEMS.values()) + _STORE_FILESYSTEMS
    _FILESYSTEMS.clear()
    _STORE_FILESYSTEMS.clear()
    for fs in filesystems:
        if getattr(fs, "_s3", None) is None:
            continue
        try:
            _close_filesystem(fs)
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            logger.warning(f"Could not close bucket session: {type(exc).__name__}: {exc}")


atexit.register(close_filesystems)
