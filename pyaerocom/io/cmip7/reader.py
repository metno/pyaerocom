# %%
"""Reader for CMIP7 model output (netcdf files and zarr stores, local or in a bucket)."""

from __future__ import annotations

from collections.abc import Callable
import logging
import time

import xarray as xr

from pyaerocom import const
from pyaerocom.exceptions import DataCoverageError, VarNotAvailableError
from pyaerocom.griddeddata import GriddedData
from pyaerocom.io.gridded_reader import GriddedReader
from pyaerocom.units.datetime import get_highest_resolution
from pyaerocom.units.helpers import get_standard_unit

from .aux_functions import (
    AUX_FUNS,
    AUX_REQUIRES,
    Cmip7File,
    list_cmip7_files,
    read_cmip7_variable,
    select_simulation,
)
from .model_variables import cmip7_variables

logger = logging.getLogger(__name__)


# The base class annotates its properties as Iterator[str], while they are lists here, as in the
# EMEP reader; hence the ``type: ignore[override]`` on them.
class ReadCmip7(GriddedReader):
    """Reader for CMIP7 files, one 2D variable (time, lat, lon) per file or zarr store.

    Files are named ``<var>_<branding>_<freq>_<region>_<grid>_<source>_<experiment>_<variant>_
    <start>-<end>.(nc|zarr)`` and all belong to one simulation, which is checked.

    Args:
        data_id: Name of the dataset.
        data_dir: Local folder, or if ``is_bucket`` a bucket location:
            ``https://host/bucket/prefix`` (endpoint from the URL) or ``s3://bucket/prefix``
            (endpoint from the AWS environment, as for the EMEP reader).
            Ceph ``tenant:bucket`` names are supported.
        stores: Alternative to ``data_dir`` for buckets: exact zarr store locations
            (``s3://bucket/key.zarr`` or ``https://host/bucket/key.zarr``). Nothing is listed and
            the stores must belong to one simulation. For ``s3://`` stores, the endpoint and
            credentials come from :func:`pyaerocom.io.bucket_access.bucket_access`.
        is_bucket: Read zarr stores from a bucket. NetCDF files are only read locally.
        bucket_is_public: Use anonymous access. Otherwise the credentials come from the AWS
            environment variables (``AWS_ACCESS_KEY_ID``, ``AWS_SECRET_ACCESS_KEY``, ...).
        source_id: Only use this model, needed if ``data_dir`` holds several.
        experiment_id: Only use this experiment, needed if ``data_dir`` holds several.
        variant_label: Only use this ensemble member, needed if ``data_dir`` holds several.
        cmip7_vars: Extra AeroCom to CMIP7 variable name mappings, updating the default ones.
    """

    def __init__(
        self,
        data_id: str | None = None,
        data_dir: str | None = None,
        *,
        stores: list[str] | None = None,
        is_bucket: bool = False,
        bucket_is_public: bool = False,
        source_id: str | None = None,
        experiment_id: str | None = None,
        variant_label: str | None = None,
        cmip7_vars: dict[str, str] | None = None,
        **kwargs,
    ) -> None:
        if kwargs:
            logger.warning(f"Ignoring unsupported keyword arguments: {sorted(kwargs)}")
        self._data_id = data_id
        assert data_dir is None or stores is None, "Give either data_dir or stores, not both"
        assert stores is None or is_bucket, "stores is only supported with is_bucket=True"
        self._data_dir = data_dir
        self._is_bucket = is_bucket
        self._bucket_is_public = bucket_is_public
        self.var_map = cmip7_variables()
        self.var_map.update(cmip7_vars or {})
        self.aux_requires = dict(AUX_REQUIRES)
        self.aux_funs = dict(AUX_FUNS)
        self._files: list[Cmip7File] = []
        location = stores if stores is not None else data_dir
        if location is not None:
            all_files = list_cmip7_files(location, is_bucket, bucket_is_public)
            self._files = select_simulation(all_files, source_id, experiment_id, variant_label)
            logger.info(
                f"Reader for {data_id}: {len(self._files)} files of simulation "
                f"{self._files[0].simulation} in {location}"
            )

    @property
    def data_id(self) -> str | None:  # type: ignore[override]
        """Name of the dataset."""
        return self._data_id

    @property
    def ts_types(self) -> list[str]:  # type: ignore[override]
        """Available frequencies."""
        return sorted({f.ts_type for f in self._files if f.ts_type is not None})

    @property
    def years_avail(self) -> list[int]:  # type: ignore[override]
        """Years covered by the file names, as integers like :class:`ReadGridded`."""
        years = {y for f in self._files for y in range(f.start_year, f.end_year + 1)}
        return sorted(years)

    @property
    def vars_provided(self) -> list[str]:  # type: ignore[override]
        """AeroCom variables that can be read, i.e. mapped and present, or computable."""
        present = {f.variable for f in self._files}
        direct = [name for name, cmip in self.var_map.items() if cmip in present]
        return direct + list(self.aux_requires)

    def __repr__(self) -> str:
        return f"ReadCmip7(data_id={self._data_id!r}, data_dir={self._data_dir!r})"

    def has_var(self, var_name: str) -> bool:
        """Check if a variable can be read.

        Args:
            var_name: AeroCom variable name (or alias).

        Returns:
            True if the variable is provided.
        """
        avail = self.vars_provided
        return var_name in avail or const.VARS[var_name].var_name_aerocom in avail

    def add_aux_compute(
        self, var_name: str, vars_required: list[str] | str, fun: Callable[..., xr.DataArray]
    ) -> None:
        """Register a variable computed from other variables.

        Args:
            var_name: AeroCom name of the variable to compute.
            vars_required: AeroCom names of the variables read to compute it.
            fun: Function taking the required :class:`xarray.DataArray` (in order).
        """
        if isinstance(vars_required, str):
            vars_required = [vars_required]
        if not callable(fun):
            raise ValueError("fun must be callable")
        self.aux_requires[var_name] = vars_required
        self.aux_funs[var_name] = fun

    def _select_ts_type(self, ts_type: str | None, flex_ts_type: bool) -> str:
        """Pick the frequency to read.

        Args:
            ts_type: Requested frequency, or None if only one frequency is available.
            flex_ts_type: Use the highest available resolution if ``ts_type`` is not available.

        Returns:
            The frequency to read.
        """
        available = self.ts_types
        if ts_type is None:
            if len(available) != 1:
                raise ValueError(f"Specify ts_type, available frequencies: {available}")
            return available[0]
        if ts_type in available:
            return ts_type
        if not flex_ts_type:
            raise DataCoverageError(f"No {ts_type} data, available frequencies: {available}")
        source_type = get_highest_resolution(available[0], *available[1:])
        logger.info(f"Requested {ts_type} unavailable, reading {source_type} ({available})")
        return source_type

    def _load_var(self, var_name_aerocom: str, ts_type: str) -> xr.DataArray:
        """Read a mapped variable, or compute an auxiliary one.

        Args:
            var_name_aerocom: AeroCom variable name.
            ts_type: Frequency to read.

        Returns:
            The data, with a ``units`` attribute.
        """
        if var_name_aerocom in self.var_map:
            cmip_name = self.var_map[var_name_aerocom]
            files = [f for f in self._files if f.variable == cmip_name and f.ts_type == ts_type]
            if not files:
                raise VarNotAvailableError(f"{var_name_aerocom} ({cmip_name}) at {ts_type}")
            brandings = sorted({f.branding for f in files})
            if len(brandings) > 1:
                raise ValueError(f"{cmip_name} has several brandings {brandings}, cannot choose")
            return read_cmip7_variable(files, self._is_bucket, self._bucket_is_public)
        if var_name_aerocom in self.aux_requires:
            required = self.aux_requires[var_name_aerocom]
            logger.info(f"Computing {var_name_aerocom} from {required}")
            return self.aux_funs[var_name_aerocom](*[self._load_var(v, ts_type) for v in required])
        raise VarNotAvailableError(f"{var_name_aerocom} is not supported")

    def read_var(
        self, var_name: str, ts_type: str | None = None, *, flex_ts_type: bool = False, **kwargs
    ) -> GriddedData:
        """Read a variable.

        Args:
            var_name: AeroCom variable name.
            ts_type: Frequency (hourly, daily, monthly, yearly). May be None if only one exists.
            flex_ts_type: Read the highest available resolution if ``ts_type`` is unavailable.
            **kwargs: Ignored, for compatibility with other readers.

        Returns:
            The data, converted to the pyaerocom standard unit of the variable.
        """
        start = time.perf_counter()
        if not self.has_var(var_name):
            raise VarNotAvailableError(var_name)
        var_name_aerocom = const.VARS[var_name].var_name_aerocom
        ts_type = self._select_ts_type(ts_type, flex_ts_type)
        logger.info(f"Reading {var_name_aerocom} ({ts_type}) for {self._data_id}")

        arr = self._load_var(var_name_aerocom, ts_type)
        arr.attrs["long_name"] = var_name_aerocom
        gridded = GriddedData(
            arr.to_iris(),
            var_name=var_name_aerocom,
            ts_type=ts_type,
            check_unit=True,
            convert_unit_on_init=True,
        )
        gridded.metadata["data_id"] = self._data_id
        gridded.metadata["from_files"] = [f.path for f in self._files]
        gridded.convert_unit(get_standard_unit(var_name))
        logger.info(
            f"Read {var_name_aerocom}: shape={gridded.shape}, units={gridded.units}, "
            f"{time.perf_counter() - start:.2f}s"
        )
        return gridded


# %%
