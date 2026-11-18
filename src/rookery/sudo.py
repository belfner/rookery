"""Sudo credential management for system link operations."""

from __future__ import annotations

import atexit
import subprocess


class SudoManager:
    """Manages sudo credentials for link operations."""

    def __init__(self) -> None:
        """Initialize sudo manager."""
        self._sudo_active = False

    def validate_and_cache(self, interactive: bool = True) -> bool:
        """
        Validate sudo credentials and cache them.

        Prompts user for password if needed. Registers cleanup handler
        to invalidate credentials on program exit.

        Parameters
        ----------
        interactive : bool
            False validates only already-cached credentials (``sudo -n``) and fails
            instead of prompting. By default True.

        Returns
        -------
        bool
            True if validation successful, False otherwise.
        """
        try:
            # Validate and cache credentials
            subprocess.run(
                ["sudo", "-v"] if interactive else ["sudo", "-n", "-v"],
                check=True,
                capture_output=True,
                timeout=30,
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError):
            return False

        self._sudo_active = True
        # Register cleanup handler
        atexit.register(self.invalidate_cache)
        return True

    def invalidate_cache(self) -> None:
        """Invalidate sudo credential cache for security."""
        if self._sudo_active:
            try:
                subprocess.run(
                    ["sudo", "-k"],
                    check=False,
                    capture_output=True,
                    timeout=5,
                )
            except (subprocess.TimeoutExpired, FileNotFoundError):
                pass
            finally:
                self._sudo_active = False

    def run_as_root(self, command: list[str]) -> subprocess.CompletedProcess[bytes]:
        """
        Run command with sudo using cached credentials.

        Parameters
        ----------
        command : list[str]
            Command and arguments to run.

        Returns
        -------
        subprocess.CompletedProcess
            Result of command execution.

        Raises
        ------
        RuntimeError
            If sudo credentials have not been validated.
        subprocess.CalledProcessError
            If the command exits non-zero.
        subprocess.TimeoutExpired
            If the command runs longer than 30 seconds.
        """
        if not self._sudo_active:
            raise RuntimeError("Sudo credentials not cached. Call validate_and_cache() first.")

        sudo_command = ["sudo"] + command
        return subprocess.run(
            sudo_command,
            check=True,
            capture_output=True,
            timeout=30,
        )
