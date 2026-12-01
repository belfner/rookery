"""Import every module of the built wheel and run its command line entry point.

Run via `make smoke-package`, which both publish targets run before uploading. The wheel is
installed into a throwaway environment holding only its declared dependencies, resolved to
the newest releases on the index, which is what a fresh install gets. This script runs
under `python -I` there, so `rookery` resolves to the installed wheel.
"""

from __future__ import annotations

import importlib
import importlib.metadata
import pkgutil
import subprocess
import sys
from pathlib import Path

import rookery


def main() -> None:
    """
    Check that the installed package imports and starts.

    Raises
    ------
    SystemExit
        When `rookery` resolves outside the throwaway environment, a module fails to
        import, or `rookery --version` fails or reports another version.
    """
    location = Path(rookery.__file__).resolve()
    if not location.is_relative_to(Path(sys.prefix).resolve()):
        raise SystemExit(f"rookery was imported from {location}, outside the throwaway environment")

    modules = [info.name for info in pkgutil.walk_packages(rookery.__path__, "rookery.")]
    failures = []
    for name in modules:
        try:
            importlib.import_module(name)
        except Exception as error:
            failures.append(f"  {name}: {type(error).__name__}: {error}")
    if len(failures) > 0:
        raise SystemExit("modules that fail to import:\n" + "\n".join(failures))

    expected = importlib.metadata.version("rookery")
    command = Path(sys.executable).parent / "rookery"
    result = subprocess.run([command, "--version"], capture_output=True, text=True)
    if result.returncode != 0 or result.stdout.strip() != expected:
        raise SystemExit(
            f"`rookery --version` exited {result.returncode} and should print {expected}:\n"
            f"{result.stdout}{result.stderr}"
        )

    print(f"smoke-package: rookery {expected} imports all {len(modules)} modules and starts")


if __name__ == "__main__":
    main()
