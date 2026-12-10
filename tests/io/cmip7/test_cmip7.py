from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

import fsspec
from fsspec.implementations.asyn_wrapper import AsyncFileSystemWrapper
import numpy as np
import pytest
import xarray as xr

from pyaerocom.exceptions import DataCoverageError, DataDimensionError, VarNotAvailableError
from pyaerocom.griddeddata import GriddedData
from pyaerocom.io.bucket_access import bucket_access
from pyaerocom.io.cmip7 import aux_functions
from pyaerocom.io.cmip7.aux_functions import (
    add_dataarrays,
    check_cmip7_dataarray,
    get_filesystem,
    list_cmip7_files,
    parse_cmip7_filename,
    parse_data_location,
    select_simulation,
)
from pyaerocom.io.cmip7.reader import ReadCmip7

NAME = "{var}_tavg-u-hxy-u_{freq}_glb_g253_{model}_historical_r1i1p1f1_{start}-{end}.{suffix}"


def make_dataset(var: str, start: str = "2010-01", periods: int = 12, **attrs) -> xr.Dataset:
    """Small noleap monthly dataset like the NorESM3 CMIP7 files."""
    time = xr.date_range(start, periods=periods, freq="MS", calendar="noleap", use_cftime=True)
    lat = np.arange(-60.0, 61.0, 30.0)
    lon = np.arange(0.0, 360.0, 90.0)
    data = np.random.default_rng(0).random((periods, lat.size, lon.size), dtype=np.float32)
    da = xr.DataArray(
        data,
        coords={"time": time, "lat": lat, "lon": lon},
        dims=("time", "lat", "lon"),
        attrs={"units": "1" if var.startswith("od") else "kg m-2 s-1", **attrs},
    )
    ds = da.to_dataset(name=var)
    ds.attrs["variable_id"] = var
    return ds


def write(folder: Path, var: str, suffix: str, model: str = "NorESM3-LM", **kwargs) -> Path:
    """Write a CMIP7 named file (``nc`` or ``zarr``) to ``folder``."""
    ds = make_dataset(var, **kwargs)
    start = kwargs.get("start", "2010-01").replace("-", "")
    end = f"{start[:4]}12"
    name = NAME.format(var=var, freq="mon", model=model, start=start, end=end, suffix=suffix)
    path = folder / name
    if suffix == "nc":
        ds.to_netcdf(path)
    else:
        ds.to_zarr(path, zarr_format=3, consolidated=False)
    return path


@pytest.fixture()
def nc_dir(tmp_path: Path) -> Path:
    write(tmp_path, "od550aer", "nc")
    write(tmp_path, "wetso4", "nc")
    return tmp_path


def test_parse_cmip7_filename():
    name = "od550aer_tavg-u-hxy-u_mon_glb_g253_NorESM3-LM_historical_r1i1p1f1_201001-201912.nc"
    parsed = parse_cmip7_filename(f"/some/dir/{name}")
    assert parsed is not None
    assert (parsed.variable, parsed.branding) == ("od550aer", "tavg-u-hxy-u")
    assert parsed.ts_type == "monthly"
    assert (parsed.source_id, parsed.start_year, parsed.end_year) == ("NorESM3-LM", 2010, 2019)
    assert parse_cmip7_filename("some/bucket/" + name.replace(".nc", ".zarr/")).suffix == ".zarr"


@pytest.mark.parametrize(
    "name",
    [
        "aerocom3_NorESM_od550aer_Column_2010_monthly.nc",
        "od550aer_tavg-u-hxy-u_mon_glb_g253_NorESM3-LM_historical_r1i1p1f1_2010.nc",
        "od550aer_tavg-u-hxy-u_mon_glb_g253_NorESM3-LM_historical_r1i1p1f1_201912-201001.nc",
        "od550aer_tavg-u-hxy-u_mon_glb_g253_NorESM3-LM_historical_r1i1p1f1_201001-201912.txt",
    ],
)
def test_parse_cmip7_filename_invalid(name: str):
    assert parse_cmip7_filename(name) is None


@pytest.mark.parametrize(
    ("data_dir", "expected"),
    [
        ("https://rgw.met.no/tenant:bucket/sub/", ("https://rgw.met.no", "tenant:bucket/sub")),
        ("s3://bucket/sub/", (None, "bucket/sub")),
        ("bucket", (None, "bucket")),
    ],
)
def test_parse_data_location(data_dir: str, expected: tuple[str | None, str]):
    assert parse_data_location(data_dir) == expected


def test_get_filesystem_endpoint_and_public(monkeypatch: pytest.MonkeyPatch):
    factory = Mock()
    monkeypatch.setattr("pyaerocom.io.bucket_access.s3fs.S3FileSystem", factory)
    monkeypatch.setattr("pyaerocom.io.bucket_sessions._FILESYSTEMS", {})
    get_filesystem("bucket/x.zarr", "https://rgw.met.no", public=True)
    assert factory.call_args.kwargs["endpoint_url"] == "https://rgw.met.no"
    assert factory.call_args.kwargs["anon"] is True
    get_filesystem("bucket/x.zarr", None, public=False)
    assert "endpoint_url" not in factory.call_args.kwargs


def test_list_and_select_simulation(nc_dir: Path, caplog: pytest.LogCaptureFixture):
    (nc_dir / "notes.txt").write_text("x")
    files = list_cmip7_files(str(nc_dir))
    assert [f.variable for f in files] == ["od550aer", "wetso4"]
    assert "notes.txt" in caplog.text

    write(nc_dir, "od550aer", "nc", model="Other-Model")
    all_files = list_cmip7_files(str(nc_dir))
    with pytest.raises(ValueError, match="2 simulations"):
        select_simulation(all_files)
    assert len(select_simulation(all_files, source_id="Other-Model")) == 1
    with pytest.raises(DataCoverageError):
        select_simulation(all_files, experiment_id="ssp585")


def test_list_missing_dir_and_empty(tmp_path: Path):
    with pytest.raises(FileNotFoundError):
        list_cmip7_files(str(tmp_path / "missing"))
    with pytest.raises(FileNotFoundError):
        list_cmip7_files(str(tmp_path))


def test_check_dataarray_rejects_levels_and_missing_units(nc_dir: Path):
    file = list_cmip7_files(str(nc_dir))[0]
    da = make_dataset("od550aer")["od550aer"]
    with pytest.raises(DataDimensionError):
        check_cmip7_dataarray(da.expand_dims(lev=[1.0, 2.0]), file)
    with pytest.raises(ValueError, match="units"):
        check_cmip7_dataarray(da.drop_attrs(), file)
    with pytest.raises(ValueError, match="monotonic"):
        check_cmip7_dataarray(da.assign_coords(lon=[0.0, 90.0, 90.0, 180.0]), file)


def test_add_dataarrays_checks_units():
    a = make_dataset("wetso4")["wetso4"]
    assert add_dataarrays(a, a).attrs["units"] == "kg m-2 s-1"
    with pytest.raises(AssertionError, match="units differ"):
        add_dataarrays(a, make_dataset("od550aer")["od550aer"])


def test_reader_netcdf(nc_dir: Path):
    reader = ReadCmip7("test", str(nc_dir))
    assert reader.ts_types == ["monthly"]
    assert reader.years_avail == [2010]
    assert {"od550aer", "wetso4"} <= set(reader.vars_provided)
    assert not reader.has_var("od550bc")
    data = reader.read_var("od550aer", "monthly")
    assert isinstance(data, GriddedData)
    assert data.shape == (12, 5, 4)
    assert data.ts_type == "monthly"
    assert data.metadata["data_id"] == "test"
    with pytest.raises(VarNotAvailableError):
        reader.read_var("od550bc")
    with pytest.raises(DataCoverageError):
        reader.read_var("od550aer", "daily")


def test_reader_concatenates_time_ranges(tmp_path: Path):
    write(tmp_path, "od550aer", "nc", start="2010-01")
    write(tmp_path, "od550aer", "nc", start="2011-01")
    reader = ReadCmip7("test", str(tmp_path))
    assert reader.years_avail == [2010, 2011]
    assert reader.read_var("od550aer").shape == (24, 5, 4)


def test_reader_rejects_overlapping_time(tmp_path: Path):
    write(tmp_path, "od550aer", "nc", start="2010-01")
    other = tmp_path / NAME.format(
        var="od550aer", freq="mon", model="NorESM3-LM", start="201006", end="201106", suffix="nc"
    )
    make_dataset("od550aer", start="2010-06").to_netcdf(other)
    with pytest.raises(ValueError, match="strictly increasing"):
        ReadCmip7("test", str(tmp_path)).read_var("od550aer")


def test_reader_zarr_local_and_bucket(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    write(tmp_path, "wetso4", "zarr")
    local = ReadCmip7("test", str(tmp_path)).read_var("wetso4")
    assert local.shape == (12, 5, 4)

    # a bucket stand-in on the local filesystem
    root_fs = AsyncFileSystemWrapper(
        fsspec.filesystem("dir", path="/", fs=fsspec.filesystem("file")), asynchronous=False
    )
    monkeypatch.setattr(aux_functions, "get_filesystem", lambda *a, **k: root_fs)
    write(tmp_path, "od550aer", "nc")  # netcdf in a bucket is skipped
    reader = ReadCmip7("test", str(tmp_path), is_bucket=True, bucket_is_public=True)
    assert reader.vars_provided == ["wetso4"]
    assert reader.read_var("wetso4").shape == (12, 5, 4)


def test_reader_explicit_stores(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root_fs = AsyncFileSystemWrapper(
        fsspec.filesystem("dir", path="/", fs=fsspec.filesystem("file")), asynchronous=False
    )
    monkeypatch.setattr(aux_functions, "get_filesystem", lambda *a, **k: root_fs)
    store = write(tmp_path, "wetso4", "zarr")
    write(tmp_path, "wetbc", "zarr")  # in the folder but not selected
    reader = ReadCmip7("test", stores=[f"s3://{store}"], is_bucket=True)
    assert reader.vars_provided == ["wetso4"]
    assert reader.read_var("wetso4").shape == (12, 5, 4)


def test_reader_explicit_stores_rejects_bad_input(tmp_path: Path):
    with pytest.raises(ValueError, match="not a supported CMIP7 zarr store"):
        ReadCmip7("test", stores=["s3://bucket/other.zarr"], is_bucket=True)
    with pytest.raises(FileNotFoundError):
        ReadCmip7("test", stores=[], is_bucket=True)
    with pytest.raises(AssertionError):
        ReadCmip7("test", str(tmp_path), stores=["s3://b/x.zarr"], is_bucket=True)


def test_get_filesystem_keeps_task_credentials(monkeypatch: pytest.MonkeyPatch):
    factory = Mock()
    monkeypatch.setattr("pyaerocom.io.bucket_access.s3fs.S3FileSystem", factory)
    monkeypatch.setattr("pyaerocom.io.bucket_sessions._FILESYSTEMS", {})
    options = {"s3://bucket/x.zarr": {"endpoint_url": "https://rgw.met.no", "key": "k"}}
    with bucket_access(options):
        get_filesystem("bucket/x.zarr", None, public=False)
    assert factory.call_args.kwargs["key"] == "k"
    assert factory.call_args.kwargs["endpoint_url"] == "https://rgw.met.no"


def test_reader_aux_variable(nc_dir: Path):
    reader = ReadCmip7("test", str(nc_dir))
    reader.add_aux_compute("drydust", ["wetso4", "wetso4"], add_dataarrays)
    assert reader.has_var("drydust")
    assert not ReadCmip7("test", str(nc_dir)).has_var("drydust")
    data = reader.read_var("drydust", "monthly")
    single = reader.read_var("wetso4", "monthly")
    np.testing.assert_allclose(data.cube.data, 2 * single.cube.data, rtol=1e-6)
