"""Configuration management for rookery."""

from __future__ import annotations

import os
import platform
import sys
import tempfile
from enum import Enum
from pathlib import Path

from rookery.arch import (
    Arch,
    normalize_arch,
)


class PathSource(Enum):
    """Source of a configuration path."""

    ENV = "environment"
    DEFAULT = "default"


class Config:
    """Centralized configuration for installation paths."""

    def __init__(self) -> None:
        """Initialize configuration from environment variables with defaults."""
        self.install_dir = self._get_path_from_env(
            "ROOKERY_INSTALL_DIR", Path("~/.local/share/rookery-programs").expanduser()
        )
        self.bin_dir = self._get_path_from_env("ROOKERY_BIN_DIR", Path("~/.local/bin").expanduser())
        self.desktop_dir = self._get_path_from_env(
            "ROOKERY_DESKTOP_DIR", Path("~/.local/share/applications").expanduser()
        )
        self.man_dir = self._get_path_from_env("ROOKERY_MAN_DIR", Path("~/.local/share/man").expanduser())
        # Parent of the private per-install download directories
        self.temp_dir = self._get_path_from_env("ROOKERY_TEMP_DIR", Path(tempfile.gettempdir()))

        # Per-program lock files live here. A user-owned directory outside the install
        # tree keeps the lock available before the install root exists and after a
        # program's directory is removed. XDG_CACHE_HOME is honoured when set.
        # The XDG spec requires an absolute value; a relative one is ignored, which also
        # keeps the lock path from depending on the working directory a command ran in.
        cache_home = os.environ.get("XDG_CACHE_HOME")
        cache_root = Path("~/.cache")
        if cache_home is not None and len(cache_home) > 0 and Path(cache_home).is_absolute():
            cache_root = Path(cache_home)
        self.lock_dir = self._get_path_from_env("ROOKERY_LOCK_DIR", (cache_root / "rookery" / "locks").expanduser())

        # Trees and state files `doctor` replaces are kept here, outside the install root.
        # XDG_STATE_HOME is honoured when set to an absolute path, as above.
        state_home = os.environ.get("XDG_STATE_HOME")
        state_root = Path("~/.local/state")
        if state_home is not None and len(state_home) > 0 and Path(state_home).is_absolute():
            state_root = Path(state_home)
        self.backup_dir = self._get_path_from_env(
            "ROOKERY_BACKUP_DIR", (state_root / "rookery" / "doctor-backups").expanduser()
        )
        self.arch = self._get_arch()

    def _get_arch(self) -> str:
        """
        Get the CPU architecture programs are installed for.

        ROOKERY_ARCH overrides the host's ``platform.machine()``; both accept the
        amd64 and arm64 aliases.

        Returns
        -------
        str
            ``uname -m`` style name. A detected name may lie outside :class:`Arch`, which
            leaves only programs that run on any architecture installable.

        Raises
        ------
        ValueError
            If ROOKERY_ARCH names an architecture outside :class:`Arch`.
        """
        env_value = os.getenv("ROOKERY_ARCH")
        if env_value is None:
            return normalize_arch(platform.machine())
        arch = normalize_arch(env_value)
        if arch not in Arch:
            raise ValueError(f"ROOKERY_ARCH must be one of {', '.join(Arch)}, got: {env_value}")
        return arch

    def _get_path_from_env(self, env_var: str, default: Path) -> Path:
        """
        Get path from environment variable or use default.

        Parameters
        ----------
        env_var : str
            Environment variable name to check.
        default : Path
            Default path if environment variable is not set.

        Returns
        -------
        Path
            Absolute path.

        Raises
        ------
        ValueError
            If environment variable contains a relative path.
        """
        env_value = os.getenv(env_var)
        if env_value is not None:
            path = Path(env_value).expanduser()

            # Validate that path is absolute
            if not path.is_absolute():
                raise ValueError(f"{env_var} must be an absolute path, got: {env_value}")

            return path.resolve()
        return default

    def get_path_source(self, path: Path) -> tuple[PathSource, str]:
        """
        Get the source of a configuration path.

        Parameters
        ----------
        path : Path
            The configured path to check.

        Returns
        -------
        tuple[PathSource, str]
            Tuple of (source_type, value) where source_type is PathSource.ENV
            or PathSource.DEFAULT, and value is the env var name or 'default'.
        """
        # Check each env var to see if it matches
        env_vars = {
            "ROOKERY_INSTALL_DIR": self.install_dir,
            "ROOKERY_BIN_DIR": self.bin_dir,
            "ROOKERY_DESKTOP_DIR": self.desktop_dir,
            "ROOKERY_MAN_DIR": self.man_dir,
            "ROOKERY_TEMP_DIR": self.temp_dir,
        }

        for env_var, config_path in env_vars.items():
            env_value = os.getenv(env_var)
            if config_path == path and env_value is not None:
                return (PathSource.ENV, env_var)

        return (PathSource.DEFAULT, "default")

    @property
    def max_parallel(self) -> int:
        """
        Maximum number of parallel install/update operations.

        Reads from the ROOKERY_MAX_PARALLEL env var, using 10 when unset and 4 when the
        value is not an integer. Clamped to a minimum of 1.

        Returns
        -------
        int
            Concurrency limit for batch operations.
        """
        value = os.getenv("ROOKERY_MAX_PARALLEL", "10")
        try:
            return max(1, int(value))
        except ValueError:
            return 4


# Module-level singleton - initialized on import
try:
    config = Config()
except ValueError as e:
    print(f"\nConfiguration Error: {e}\n", file=sys.stderr)
    sys.exit(1)
