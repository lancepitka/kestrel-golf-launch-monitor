"""TOML config loading.

Each component defines its settings as a msgspec Struct with defaults and loads them
with load_config(). Unknown keys are an error, so a typo in a config file is caught
at start-up instead of being silently ignored.
"""

import os
from pathlib import Path
from typing import TypeVar

import msgspec

T = TypeVar("T")

CONFIG_DIR_ENV = "KESTREL_CONFIG_DIR"


class ConfigError(ValueError):
    pass


class Section(msgspec.Struct, kw_only=True, forbid_unknown_fields=True):
    """Base class for config sections."""


def config_dir() -> Path:
    """The folder config files are read from: $KESTREL_CONFIG_DIR, or ./config."""
    return Path(os.environ.get(CONFIG_DIR_ENV, "config"))


def load_config(path: str | Path | None, cls: type[T], *, default_name: str | None = None) -> T:
    """Load `path` as `cls`.

    With path None, read `default_name` from the config folder if it exists, and fall
    back to the built-in defaults if it does not. A path given explicitly must exist.
    """
    if path is None:
        candidate = config_dir() / default_name if default_name else None
        if candidate is None or not candidate.is_file():
            return msgspec.convert({}, cls)
        path = candidate
    path = Path(path)
    try:
        return msgspec.toml.decode(path.read_bytes(), type=cls)
    except FileNotFoundError as exc:
        raise ConfigError(f"config file not found: {path}") from exc
    except msgspec.MsgspecError as exc:
        raise ConfigError(f"{path}: {exc}") from exc
