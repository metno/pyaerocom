"""Task-scoped connection settings must not leak into configs or other tasks."""

from unittest.mock import Mock

import pytest
from aiobotocore.stub import AioStubber
from botocore.exceptions import ParamValidationError
from zarr.storage import FsspecStore

from pyaerocom.io.bucket_access import bucket_access, get_bucket_filesystem


def test_source_options_are_exact_scoped_and_restored(monkeypatch):
    """Multiple endpoints/credentials coexist without changing AWS environment."""
    factory = Mock()
    monkeypatch.setattr("pyaerocom.io.bucket_access.s3fs.S3FileSystem", factory)
    with bucket_access(
        {
            "s3://bucket/model.zarr": {"key": "first", "secret": "private"},
            "s3://other/model.zarr": {"key": "second", "endpoint_url": "https://example.org"},
        }
    ):
        get_bucket_filesystem("bucket/model.zarr")
        assert factory.call_args.kwargs["key"] == "first"
        get_bucket_filesystem("s3://other/model.zarr")
        assert factory.call_args.kwargs["key"] == "second"
        get_bucket_filesystem("bucket/unselected.zarr")
        assert "key" not in factory.call_args.kwargs
        get_bucket_filesystem("bucket/model.zarr", public=True)
        assert factory.call_args.kwargs["anon"] is True
        assert "secret" not in factory.call_args.kwargs
    get_bucket_filesystem("bucket/model.zarr")
    assert "secret" not in factory.call_args.kwargs


def test_context_restored_after_failure(monkeypatch):
    """Failed evaluations cannot affect the following job's access."""
    factory = Mock()
    monkeypatch.setattr("pyaerocom.io.bucket_access.s3fs.S3FileSystem", factory)
    with pytest.raises(RuntimeError), bucket_access({"bucket/model.zarr": {"secret": "private"}}):
        raise RuntimeError("evaluation failed")
    get_bucket_filesystem("bucket/model.zarr")
    assert "secret" not in factory.call_args.kwargs


@pytest.mark.asyncio
@pytest.mark.parametrize("refresh", [False, True])
async def test_tenant_bucket_survives_zarr_clone_and_client_refresh(refresh: bool) -> None:
    """Zarr's real asynchronous filesystem clone must retain tenant support."""
    from botocore import handlers

    before = list(handlers.BUILTIN_HANDLERS)
    uri = "s3://tenant:bucket/model.zarr"
    with bucket_access({uri: {"endpoint_url": "https://example.invalid"}}):
        filesystem = get_bucket_filesystem(uri, public=True)
    filesystem.connect()
    store = FsspecStore.from_mapper(
        filesystem.get_mapper("tenant:bucket/model.zarr"), read_only=True,
    )
    asynchronous = store.fs
    try:
        client = await asynchronous.set_session()
        if refresh:
            await client.__aexit__(None, None, None)
            client = await asynchronous.set_session(refresh=True)
        params = {"Bucket": "tenant:bucket", "Prefix": "model.zarr/"}
        with AioStubber(client) as stubber:
            stubber.add_response("list_objects_v2", {"Contents": []}, params)
            result = await asynchronous._call_s3("list_objects_v2", **params)
            assert result["Contents"] == []
            stubber.assert_no_pending_responses()
    finally:
        await asynchronous._s3creator.__aexit__(None, None, None)
        filesystem.close_session(filesystem.loop, filesystem._s3creator)
    assert handlers.BUILTIN_HANDLERS == before


@pytest.mark.asyncio
async def test_ordinary_filesystems_keep_aws_bucket_validation() -> None:
    """Tenant exceptions must not relax another filesystem's AWS validation."""
    uri = "s3://ordinary-bucket/model.zarr"
    with bucket_access({uri: {"endpoint_url": "https://example.invalid"}}):
        filesystem = get_bucket_filesystem(uri, public=True)
    try:
        with AioStubber(filesystem.s3) as stubber:
            stubber.add_response(
                "list_objects_v2", {"Contents": []}, {"Bucket": "tenant:bucket"},
            )
            with pytest.raises(ParamValidationError):
                await filesystem._call_s3("list_objects_v2", Bucket="tenant:bucket")
    finally:
        filesystem.close_session(filesystem.loop, filesystem._s3creator)


@pytest.mark.parametrize("prefix,trailing", [("", ""), ("nested/", "/")])
def test_readgridded_loads_selected_zarr_with_task_scoped_access(
    tmp_path, monkeypatch, prefix, trailing
):
    """Discovery and actual Iris reads both use the same source-specific options."""
    import fsspec
    import numpy as np
    import xarray as xr

    from pyaerocom.io.readgridded import ReadGridded

    name = "aerocom3_TEST_od550aer_Column_2024_monthly.zarr"
    store = tmp_path / name
    data = xr.Dataset(
        {"od550aer": (("time", "lat", "lon"), np.ones((12, 2, 2)))},
        coords={
            "time": np.arange("2024-01", "2025-01", dtype="datetime64[M]"),
            "lat": [-10.0, 10.0],
            "lon": [0.0, 20.0],
        },
    )
    data.od550aer.attrs.update(units="1", long_name="Aerosol optical depth")
    data.lat.attrs.update(standard_name="latitude", units="degrees_north")
    data.lon.attrs.update(standard_name="longitude", units="degrees_east")
    data.time.attrs["standard_name"] = "time"
    data.to_zarr(store, zarr_format=2)
    filesystem = Mock()
    filesystem.get_mapper.return_value = fsspec.get_mapper(str(store))
    factory = Mock(return_value=filesystem)
    monkeypatch.setattr("pyaerocom.io.bucket_access.s3fs.S3FileSystem", factory)
    uri = f"s3://bucket/{prefix}{name}{trailing}"
    with bucket_access({uri: {"key": "private-key", "secret": "private-secret"}}):
        reader = ReadGridded(data_id="TEST", data_dir=uri, is_bucket=True)
        assert reader.files == [uri.rstrip("/")]
        result = reader.read_var("od550aer", start=2024, ts_type="monthly")
        assert result.shape == (12, 2, 2)
        assert np.allclose(result.cube.data, 1)
        assert factory.call_args.kwargs["secret"] == "private-secret"
