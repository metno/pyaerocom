# %%
"""Auxiliary functions for the CMIP7 reader: file names, buckets, validation, aux variables."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
import logging
import os
from pathlib import PurePosixPath
import re
import time
from typing import Any
from urllib.parse import urlsplit

import xarray as xr

from pyaerocom.exceptions import DataDimensionError, DataCoverageError
from pyaerocom.io.bucket_access import bucket_access, current_access
from pyaerocom.io.bucket_sessions import get_shared_filesystem, open_zarr_shared

logger = logging.getLogger(__name__)

#: CMIP7 frequency codes (as used in file names) mapped to pyaerocom ts_types
FREQ_CODES: dict[str, str] = {"1hr": "hourly", "day": "daily", "mon": "monthly", "yr": "yearly"}

#: File suffixes that can be read. NetCDF files are only read from local disk, not from buckets
NETCDF_SUFFIX = ".nc"
ZARR_SUFFIX = ".zarr"

#: Expected dimensions of the (2D, single level) variables
EXPECTED_DIMS = ("time", "lat", "lon")

#: Number of digits of the start/end of the time range in file names (YYYY, YYYYMM, YYYYMMDD, ...)
TIMERANGE_DIGITS = (4, 6, 8, 10, 12, 14)

#: <variable>_<branding>_<frequency>_<region>_<grid>_<source>_<experiment>_<variant>_<start>-<end>
FILENAME_PATTERN = re.compile(
    r"^(?P<variable>[A-Za-z0-9]+)_(?P<branding>[A-Za-z0-9-]+)_(?P<frequency>[A-Za-z0-9]+)"
    r"_(?P<region>[A-Za-z0-9-]+)_(?P<grid_label>[A-Za-z0-9-]+)_(?P<source_id>[A-Za-z0-9-]+)"
    r"_(?P<experiment_id>[A-Za-z0-9-]+)_(?P<variant_label>[A-Za-z0-9-]+)"
    r"_(?P<start>\d+)-(?P<end>\d+)(?P<suffix>\.nc|\.zarr)$"
)

#: Names of the fields that, together, identify one simulation
SIMULATION_FIELDS = ("source_id", "experiment_id", "variant_label", "grid_label", "region")


@dataclass(frozen=True)
class Cmip7File:
    """A CMIP7 file (netcdf file or zarr store) parsed from its name.

    Attributes:
        path: Full path (local path, or ``bucket/key`` for buckets).
        variable: CMIP7 variable name, e.g. ``od550aer``.
        branding: Branding suffix, e.g. ``tavg-u-hxy-u``.
        frequency: CMIP7 frequency code, e.g. ``mon``.
        region: Region label, e.g. ``glb``.
        grid_label: Grid label, e.g. ``g253``.
        source_id: Model name, e.g. ``NorESM3-LM``.
        experiment_id: Experiment, e.g. ``historical``.
        variant_label: Ensemble member, e.g. ``r1i1p1f1``.
        start_year: First year of the time range in the file name.
        end_year: Last year of the time range in the file name.
        suffix: ``.nc`` or ``.zarr``.
        endpoint_url: Object store endpoint for bucket files, None otherwise.
    """

    path: str
    variable: str
    branding: str
    frequency: str
    region: str
    grid_label: str
    source_id: str
    experiment_id: str
    variant_label: str
    start_year: int
    end_year: int
    suffix: str
    endpoint_url: str | None = None

    @property
    def ts_type(self) -> str | None:
        """The pyaerocom ts_type, or None if the frequency is not supported."""
        return FREQ_CODES.get(self.frequency)

    @property
    def simulation(self) -> tuple[str, ...]:
        """Values of :data:`SIMULATION_FIELDS`, identifying the simulation."""
        return tuple(getattr(self, name) for name in SIMULATION_FIELDS)


def parse_cmip7_filename(path: str) -> Cmip7File | None:
    """Parse a CMIP7 file name.

    Args:
        path: Path of a file or zarr store. Only the last path component is parsed.

    Returns:
        The parsed file, or None if the name does not follow the CMIP7 convention.
    """
    name = PurePosixPath(str(path).rstrip("/")).name
    match = FILENAME_PATTERN.match(name)
    if match is None:
        return None
    fields = match.groupdict()
    start, end = fields.pop("start"), fields.pop("end")
    if len(start) not in TIMERANGE_DIGITS or len(end) not in TIMERANGE_DIGITS:
        return None
    start_year, end_year = int(start[:4]), int(end[:4])
    if end_year < start_year:
        return None
    return Cmip7File(
        path=str(path).rstrip("/"), start_year=start_year, end_year=end_year, **fields
    )


def select_simulation(
    files: list[Cmip7File],
    source_id: str | None = None,
    experiment_id: str | None = None,
    variant_label: str | None = None,
) -> list[Cmip7File]:
    """Filter files by simulation and make sure they belong to a single simulation.

    Args:
        files: Parsed files.
        source_id: Only keep this model, if given.
        experiment_id: Only keep this experiment, if given.
        variant_label: Only keep this ensemble member, if given.

    Returns:
        The files of the one remaining simulation.

    Raises:
        DataCoverageError: If no file remains.
        ValueError: If the files belong to several simulations (the choice is never guessed).
    """
    wanted = {
        "source_id": source_id,
        "experiment_id": experiment_id,
        "variant_label": variant_label,
    }
    kept = [f for f in files if all(v is None or getattr(f, k) == v for k, v in wanted.items())]
    if not kept:
        raise DataCoverageError(
            f"No CMIP7 files left after filtering on {wanted}; {len(files)} files before filtering"
        )
    simulations = sorted({f.simulation for f in kept})
    if len(simulations) > 1:
        raise ValueError(
            f"Files of {len(simulations)} simulations found, specify source_id, experiment_id "
            f"and/or variant_label to select one. Fields {SIMULATION_FIELDS}: {simulations}"
        )
    return kept


def parse_data_location(data_dir: str) -> tuple[str | None, str]:
    """Split a bucket location into an optional endpoint URL and the ``bucket/prefix`` path.

    Args:
        data_dir: ``https://host/bucket/prefix`` (endpoint taken from the URL), or
            ``s3://bucket/prefix`` / ``bucket/prefix`` (endpoint from the AWS environment).

    Returns:
        Tuple of endpoint URL (or None) and the path ``bucket/prefix`` without trailing slash.
    """
    if data_dir.startswith(("http://", "https://")):
        parts = urlsplit(data_dir)
        assert parts.netloc and parts.path.strip("/"), f"No bucket found in URL {data_dir}"
        return f"{parts.scheme}://{parts.netloc}", parts.path.strip("/")
    return None, data_dir.removeprefix("s3://").strip("/")


#: Datasets opened from buckets, so that a file is opened only once.
_BUCKET_DATASETS: dict[tuple[str, bool], xr.Dataset] = {}


def get_filesystem(path: str, endpoint_url: str | None, public: bool) -> Any:
    """Get the shared s3fs filesystem for a bucket path, supporting Ceph ``tenant:bucket`` names.

    Args:
        path: Bucket path ``bucket/prefix``.
        endpoint_url: Endpoint of the object store, or None to use the AWS environment.
        public: Use anonymous access. Otherwise credentials come from the AWS environment.

    Returns:
        The filesystem, reused for the same bucket and options and closed at exit.
    """
    options = dict(current_access())
    if endpoint_url:
        options[path] = {"endpoint_url": endpoint_url, **options.get(path, {})}
    with bucket_access(options):
        return get_shared_filesystem(path, public=public)


def list_cmip7_files(
    data_dir: str | list[str], is_bucket: bool = False, bucket_is_public: bool = False
) -> list[Cmip7File]:
    """List the CMIP7 files (netcdf files and zarr stores) directly in a folder or bucket prefix.

    Entries that do not follow the CMIP7 naming are skipped with a warning, as are netcdf files
    in buckets and files with a frequency that pyaerocom does not support.

    Args:
        data_dir: Local folder, or bucket location (see :func:`parse_data_location`). For buckets
            it may also be a list of exact zarr store locations (``s3://bucket/key.zarr`` or
            ``https://host/bucket/key.zarr``), which are used as given without listing; the
            endpoint and credentials of ``s3://`` stores come from :func:`bucket_access`.
        is_bucket: Whether ``data_dir`` is a bucket.
        bucket_is_public: Use anonymous access to the bucket.

    Returns:
        Parsed files, sorted by variable, frequency and start year.

    Raises:
        FileNotFoundError: If ``data_dir`` does not exist or holds no usable file.
    """
    start = time.perf_counter()
    endpoint: str | None = None
    if isinstance(data_dir, list):
        assert is_bucket, "A list of stores is only supported for buckets"
        return _explicit_cmip7_stores(data_dir)
    if is_bucket:
        endpoint, path = parse_data_location(data_dir)
        fs = get_filesystem(path, endpoint, bucket_is_public)
        paths = [str(p) for p in fs.ls(path, detail=False)]
    else:
        if not os.path.isdir(data_dir):
            raise FileNotFoundError(data_dir)
        paths = [os.path.join(data_dir, name) for name in sorted(os.listdir(data_dir))]
    logger.info(f"Listed {len(paths)} entries in {data_dir} in {time.perf_counter() - start:.2f}s")

    files: list[Cmip7File] = []
    for entry in paths:
        parsed = parse_cmip7_filename(entry)
        if parsed is None:
            logger.warning(f"Skipping {entry}: name does not follow the CMIP7 convention")
        elif parsed.ts_type is None:
            logger.warning(f"Skipping {entry}: frequency {parsed.frequency} is not supported")
        elif is_bucket and parsed.suffix != ZARR_SUFFIX:
            logger.warning(f"Skipping {entry}: only zarr stores are read from buckets")
        else:
            files.append(replace(parsed, endpoint_url=endpoint) if is_bucket else parsed)
    if not files:
        raise FileNotFoundError(f"No CMIP7 files found in {data_dir} (entries: {len(paths)})")
    files.sort(key=lambda f: (f.variable, f.frequency, f.start_year, f.path))
    logger.info(f"Found {len(files)} CMIP7 files in {data_dir}")
    return files


def _explicit_cmip7_stores(locations: list[str]) -> list[Cmip7File]:
    """Parse an explicit list of zarr store locations in buckets.

    Args:
        locations: Store locations, see :func:`list_cmip7_files`.

    Returns:
        Parsed stores, sorted like :func:`list_cmip7_files`.

    Raises:
        FileNotFoundError: If the list is empty.
        ValueError: If a store does not follow the CMIP7 naming, is not zarr, or uses an
            unsupported frequency (an explicit selection is never silently skipped).
    """
    if not locations:
        raise FileNotFoundError("No CMIP7 stores given")
    files: list[Cmip7File] = []
    for location in locations:
        endpoint, path = parse_data_location(location)
        parsed = parse_cmip7_filename(path)
        if parsed is None or parsed.suffix != ZARR_SUFFIX or parsed.ts_type is None:
            raise ValueError(f"{path} is not a supported CMIP7 zarr store")
        files.append(replace(parsed, endpoint_url=endpoint))
    files.sort(key=lambda f: (f.variable, f.frequency, f.start_year, f.path))
    logger.info(f"Using {len(files)} explicitly selected CMIP7 stores")
    return files


def _open_zarr(store: Any) -> xr.Dataset:
    """Open a zarr store with consolidated metadata, falling back to non-consolidated."""
    try:
        return xr.open_zarr(store, consolidated=True)
    except (KeyError, ValueError, FileNotFoundError):
        logger.info("No consolidated metadata, reading non-consolidated")
        return xr.open_zarr(store, consolidated=False)


def _open_bucket_zarr(file: Cmip7File, public: bool) -> xr.Dataset:
    """Open a zarr store in a bucket, keeping track of the filesystem zarr creates for it."""
    fs = get_filesystem(file.path, file.endpoint_url, public)
    try:
        return open_zarr_shared(fs, file.path, consolidated=True)
    except (KeyError, ValueError, FileNotFoundError):
        logger.info("No consolidated metadata, reading non-consolidated")
        return open_zarr_shared(fs, file.path, consolidated=False)


def open_cmip7_dataset(
    file: Cmip7File, is_bucket: bool = False, bucket_is_public: bool = False
) -> xr.Dataset:
    """Lazily open a netcdf file or zarr store.

    Args:
        file: The file to open.
        is_bucket: Whether the file is in a bucket (zarr only).
        bucket_is_public: Use anonymous access to the bucket.

    Returns:
        The lazily loaded dataset.
    """
    logger.info(f"Opening {file.path} (bucket={is_bucket})")
    if is_bucket:
        key = (file.path, bucket_is_public)
        if key not in _BUCKET_DATASETS:
            _BUCKET_DATASETS[key] = _open_bucket_zarr(file, bucket_is_public)
        return _BUCKET_DATASETS[key]
    if file.suffix == ZARR_SUFFIX:
        return _open_zarr(file.path)
    return xr.open_dataset(file.path, chunks={})


def check_cmip7_dataarray(da: xr.DataArray, file: Cmip7File) -> xr.DataArray:
    """Validate the variable of a file against what the reader assumes.

    Args:
        da: The variable as read from ``file``.
        file: The file it came from.

    Returns:
        The variable with dimensions ordered as :data:`EXPECTED_DIMS`.

    Raises:
        DataDimensionError: If dimensions are not time, lat and lon only.
        ValueError: If units, coordinates or time axis are invalid.
    """
    if set(da.dims) != set(EXPECTED_DIMS):
        raise DataDimensionError(
            f"{file.path}: {file.variable} has dims {da.dims}, only 2D data with dims "
            f"{EXPECTED_DIMS} are supported (no levels)"
        )
    if not isinstance(da.attrs.get("units"), str):
        raise ValueError(f"{file.path}: {file.variable} has no 'units' attribute")
    for name, lower, upper in (("lat", -90.0, 90.0), ("lon", -180.0, 360.0)):
        values = da[name].values
        if not (values.min() >= lower and values.max() <= upper):
            raise ValueError(f"{file.path}: {name} outside [{lower}, {upper}]")
        steps = values[1:] - values[:-1]
        if not ((steps > 0).all() or (steps < 0).all()):
            raise ValueError(f"{file.path}: {name} is not strictly monotonic")
    return da.transpose(*EXPECTED_DIMS)


def read_cmip7_variable(
    files: list[Cmip7File], is_bucket: bool = False, bucket_is_public: bool = False
) -> xr.DataArray:
    """Read one variable from one or more files and concatenate them in time.

    Args:
        files: Files of one variable, frequency and simulation (several time ranges allowed).
        is_bucket: Whether the files are in a bucket.
        bucket_is_public: Use anonymous access to the bucket.

    Returns:
        The validated variable with a strictly increasing time axis.

    Raises:
        ValueError: If the variable is missing in a file or the time axis is not valid.
    """
    arrays = []
    for file in sorted(files, key=lambda f: f.start_year):
        ds = open_cmip7_dataset(file, is_bucket, bucket_is_public)
        if file.variable not in ds.data_vars:
            raise ValueError(f"{file.path}: variable {file.variable} not in {list(ds.data_vars)}")
        declared = ds.attrs.get("variable_id", file.variable)
        if declared != file.variable:
            raise ValueError(f"{file.path}: variable_id {declared} differs from file name")
        arrays.append(check_cmip7_dataarray(ds[file.variable], file))
    da = arrays[0] if len(arrays) == 1 else xr.concat(arrays, dim="time", combine_attrs="override")
    times = da["time"].values
    if len(times) > 1 and not (times[1:] > times[:-1]).all():
        raise ValueError(f"{files[0].variable}: time axis is not strictly increasing")
    logger.info(
        f"Read {files[0].variable} from {len(files)} files: shape={da.shape}, "
        f"time={times[0]} - {times[-1]}, units={da.attrs['units']}"
    )
    return da


def add_dataarrays(*arrays: xr.DataArray) -> xr.DataArray:
    """Sum DataArrays, keeping the units of the first one. For auxiliary variables.

    Args:
        *arrays: DataArrays with identical units and grids.

    Returns:
        The sum.
    """
    assert len(arrays) > 0, "at least one DataArray is needed"
    assert all(a.attrs.get("units") == arrays[0].attrs.get("units") for a in arrays), (
        f"units differ: {[a.attrs.get('units') for a in arrays]}"
    )
    result = arrays[0]
    for array in arrays[1:]:
        result = result + array
    result.attrs["units"] = arrays[0].attrs["units"]
    return result


#: Auxiliary variables: AeroCom name -> AeroCom names of the variables required to compute it
AUX_REQUIRES: dict[str, list[str]] = {}

#: Auxiliary variables: AeroCom name -> function computing it from the required DataArrays
AUX_FUNS: dict[str, Callable[..., xr.DataArray]] = {}

# %%
