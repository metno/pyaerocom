"""Mapping between AeroCom variable names and CMIP7 variable names."""

import tomllib

from pyaerocom.data import resources

_VARIABLES = "cmip7_variables.toml"


def cmip7_variables() -> dict[str, str]:
    """Read the variable definitions from ``cmip7_variables.toml``.

    Returns:
        Dictionary with AeroCom variable names as keys and CMIP7 variable names as values.
    """
    assert resources.is_resource(__package__, _VARIABLES), f"{_VARIABLES} missing in {__package__}"
    variables = tomllib.loads(resources.read_text(__package__, _VARIABLES))
    return variables["cmip7_variables"]
