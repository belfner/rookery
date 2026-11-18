"""Installation utilities for archive extraction and cleanup."""

from __future__ import annotations

import fnmatch
import re
import shutil
import subprocess
import tarfile
import tempfile
import zipfile
from pathlib import Path

from rookery.config import config
from rookery.file_io import atomic_copy


class Installer:
    """
    Handles archive extraction and system package installation.

    Holds the download directory for an install and extracts archives into place.
    """

    def __init__(self, download_dir: Path | None = None) -> None:
        """
        Initialize installer.

        Parameters
        ----------
        download_dir : Path, optional
            Directory for temporary downloads. Defaults to ROOKERY_TEMP_DIR, or the system temp directory.
        """
        if download_dir is None:
            download_dir = config.temp_dir
        self.download_dir = download_dir
        self.download_dir.mkdir(parents=True, exist_ok=True)

    def extract_archive(self, archive_path: Path, dest_dir: Path) -> None:
        """
        Extract archive to destination directory.

        Automatically detects archive type from file extension and uses
        appropriate extraction method.

        Parameters
        ----------
        archive_path : Path
            Path to archive file.
        dest_dir : Path
            Destination directory for extraction.

        Raises
        ------
        ValueError
            If archive type is not supported.
        """
        dest_dir.mkdir(parents=True, exist_ok=True)

        suffix = archive_path.suffix.lower()
        if suffix in (".tar", ".tgz") or archive_path.name.endswith((".tar.gz", ".tar.xz", ".tar.bz2")):
            with tarfile.open(archive_path) as tar:
                tar.extractall(dest_dir, filter="data")
        elif suffix == ".zip":
            with zipfile.ZipFile(archive_path) as zf:
                zf.extractall(dest_dir)
        else:
            raise ValueError(f"Unsupported archive type: {suffix}")

    def extract_specific_files(
        self,
        archive_path: Path,
        file_patterns: dict[str, str],
        dest_dir: Path,
    ) -> dict[str, Path]:
        """
        Extract specific files from archive using glob patterns.

        Parameters
        ----------
        archive_path : Path
            Path to archive file.
        file_patterns : dict[str, str]
            Mapping of glob pattern -> destination filename.
            Pattern is matched against full paths in archive.
            Destination is relative to dest_dir.
        dest_dir : Path
            Destination directory for extracted files.

        Returns
        -------
        dict[str, Path]
            Mapping of pattern -> extracted file path.

        Raises
        ------
        ValueError
            If archive type is not supported or pattern not found.

        Examples
        --------
        Extract man page from source archive:
            extract_specific_files(
                archive_path=Path("/tmp/dust-1.2.3.tar.gz"),
                file_patterns={"*/man-page/dust.1": "dust.1"},
                dest_dir=Path("/opt/tools/dust")
            )
        """
        dest_dir.mkdir(parents=True, exist_ok=True)
        extracted: dict[str, Path] = {}

        # Extract to temporary directory first
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)

            # Extract entire archive to temp
            self.extract_archive(archive_path, tmp_path)

            # Find and copy matching files
            for pattern, dest_name in file_patterns.items():
                matched = False
                for file_path in tmp_path.rglob("*"):
                    if not file_path.is_file():
                        continue

                    # Get relative path from tmpdir
                    rel_path = str(file_path.relative_to(tmp_path))

                    # Check if matches pattern
                    if fnmatch.fnmatch(rel_path, pattern):
                        # Copy to destination
                        dest_file = dest_dir / dest_name
                        atomic_copy(file_path, dest_file)
                        extracted[pattern] = dest_file
                        matched = True
                        break

                if not matched:
                    raise ValueError(f"Pattern '{pattern}' not found in archive")

        return extracted

    def get_deb_dependencies(self, deb_path: Path, main_package_name: str) -> list[dict[str, str]]:
        """
        Get list of additional dependencies that would be installed with .deb package.

        Uses apt-get simulation to determine what packages would be installed.
        Filters out the main package itself and returns only additional dependencies.

        Parameters
        ----------
        deb_path : Path
            Path to .deb file.
        main_package_name : str
            Name of the main package being installed (will be filtered out).

        Returns
        -------
        list[dict[str, str]]
            List of additional dependency packages with 'name', 'version', 'status' keys.
            Status is one of: 'new', 'already-installed'.
            The main package itself is not included in this list.

        Raises
        ------
        FileNotFoundError
            If deb_path does not exist.
        RuntimeError
            If apt command fails.
        """
        if not deb_path.exists():
            raise FileNotFoundError(f".deb file not found: {deb_path}")

        try:
            result = subprocess.run(
                ["apt-get", "install", "-s", str(deb_path)],
                capture_output=True,
                text=True,
                check=True,
            )
        except subprocess.CalledProcessError as e:
            raise RuntimeError(f"Failed to check dependencies: {e.stderr}") from e

        # Each package apt would install or upgrade appears on exactly one "Inst" line;
        # the indented summary sections also list suggested packages apt leaves out.
        pkg_names: list[str] = []
        for line in result.stdout.splitlines():
            match = re.match(r"^Inst (\S+)", line)
            if match is None:
                continue
            pkg_name = match.group(1)
            if pkg_name != main_package_name and pkg_name not in pkg_names:
                pkg_names.append(pkg_name)

        packages = []
        for pkg_name in pkg_names:
            version_result = subprocess.run(
                ["apt-cache", "policy", pkg_name],
                capture_output=True,
                text=True,
            )

            version_match = re.search(r"Candidate:\s+(\S+)", version_result.stdout)
            version = version_match.group(1) if version_match else "unknown"

            installed_match = re.search(r"Installed:\s+(\S+)", version_result.stdout)
            is_installed = installed_match and installed_match.group(1) != "(none)"

            packages.append(
                {
                    "name": pkg_name,
                    "version": version,
                    "status": "already-installed" if is_installed else "new",
                }
            )

        return packages

    @staticmethod
    def _require_installed_version(deb_path: Path, package_name: str) -> None:
        """
        Confirm a .deb carries the package and version dpkg has installed.

        Parameters
        ----------
        deb_path : Path
            Path to .deb file.
        package_name : str
            Package dpkg should have installed.

        Raises
        ------
        RuntimeError
            The .deb names another package or version, or dpkg cannot report one.
        """
        try:
            fields = subprocess.run(
                ["dpkg-deb", "-f", str(deb_path), "Package", "Version"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            installed = subprocess.run(
                ["dpkg-query", "-W", "-f", "${Version}", package_name],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
        except (OSError, subprocess.CalledProcessError) as error:
            raise RuntimeError(f"Could not compare the {package_name} package with dpkg: {error}") from error
        values = dict(line.split(": ", 1) for line in fields.splitlines() if ": " in line)
        if values.get("Package") != package_name or values.get("Version") != installed:
            raise RuntimeError(
                f"The downloaded package is {values.get('Package')} {values.get('Version')}, while dpkg has "
                f"{package_name} {installed}; reinstalling it would change the installed version"
            )

    def install_deb_systemwide(
        self,
        deb_path: Path,
        package_name: str,
        reinstall: bool = False,
    ) -> None:
        """
        Install .deb package system-wide using apt.

        Requires sudo privileges. Uses apt install to handle dependencies
        automatically.

        Parameters
        ----------
        deb_path : Path
            Path to .deb file.
        package_name : str
            Name of package being installed (for error messages).
        reinstall : bool
            Reinstall the package in place. The .deb must carry the package name and
            the exact version dpkg has installed, so the repair never changes the
            version. By default False.

        Raises
        ------
        FileNotFoundError
            If deb_path does not exist.
        RuntimeError
            If apt install fails or sudo not available.
        """
        if not deb_path.exists():
            raise FileNotFoundError(f".deb file not found: {deb_path}")

        if shutil.which("sudo") is None:
            raise RuntimeError("sudo command not found - required for system installation")

        command = ["sudo", "apt", "install", "-y", str(deb_path)]
        if reinstall:
            self._require_installed_version(deb_path, package_name)
            command.insert(3, "--reinstall")

        try:
            subprocess.run(
                command,
                check=True,
                capture_output=True,
            )
        except subprocess.CalledProcessError as e:
            output = e.stdout.decode() if e.stdout else ""
            output += e.stderr.decode() if e.stderr else ""
            raise RuntimeError(f"Failed to install {package_name}: {output}") from e
