"""Task-scoped S3 connection options, kept outside serializable evaluation configs."""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

import s3fs
from botocore.handlers import validate_bucket_name
from fsspec.asyn import sync_wrapper

_ACCESS: ContextVar[Mapping[str, dict[str, Any]]] = ContextVar("bucket_access", default={})


class _TenantS3FileSystem(s3fs.S3FileSystem):
    """Keep Ceph tenant support scoped to clients, including Zarr-created clones."""

    cachable = False  # codespell:ignore cachable

    async def set_session(
        self, refresh: bool = False, kwargs: dict[str, Any] | None = None,
    ) -> Any:
        """Remove AWS-only bucket validation whenever this client's session changes."""
        client = await super().set_session(refresh=refresh, kwargs=kwargs or {})
        client.meta.events.unregister("before-parameter-build.s3", validate_bucket_name)
        return client

    _connect = set_session
    connect = sync_wrapper(set_session)


def current_access() -> Mapping[str, dict[str, Any]]:
    """Return the task-local S3 options (normalized store path to s3fs options) set so far."""
    return _ACCESS.get()


@contextmanager
def bucket_access(sources: Mapping[str, dict[str, Any]]) -> Iterator[None]:
    """Provide exact-source s3fs options for an evaluation without global AWS state.

    Args:
        sources: S3 store URI to s3fs options. Values may contain credentials;
            callers must not log them. Options apply only to these exact stores.

    Yields:
        Nothing. Previous connection options are restored when the task exits.
    """
    token = _ACCESS.set(
        {key.removeprefix("s3://").rstrip("/"): value for key, value in sources.items()}
    )
    try:
        yield
    finally:
        _ACCESS.reset(token)


def get_bucket_filesystem(source: str, public: bool = False) -> s3fs.S3FileSystem:
    """Create a filesystem using task-local options or the usual AWS defaults.

    Args:
        source: Exact S3 store path, with or without the s3:// prefix.
        public: Request anonymous access, ignoring ambient AWS credentials.

    Returns:
        Filesystem with source-specific credentials and endpoint settings.
    """
    path = str(source).removeprefix("s3://").rstrip("/")
    options = dict(_ACCESS.get().get(path, {}))
    if public:
        options = {
            key: value
            for key, value in options.items()
            if key not in {"key", "secret", "token", "profile"}
        }
        options["anon"] = True
    filesystem = _TenantS3FileSystem if ":" in path.split("/")[0] else s3fs.S3FileSystem
    return filesystem(**options, skip_instance_cache=True)
