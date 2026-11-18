"""Audacity - Audio editor and recorder."""

from __future__ import annotations

import re
from pathlib import Path

from rookery.arch import Arch
from rookery.config import config
from rookery.fetching import (
    Asset,
    GitHubFetcher,
)
from rookery.github_program import GitHubProgram
from rookery.github_utils import get_github_asset_url
from rookery.operations import (
    DownloadFile,
    InstallOperation,
    MakeExecutable,
)
from rookery.program import LinkCapabilities


# Architecture names in the AppImage asset names: 3.0.3-3.1.3 and 4.x spell x86_64 as
# "x86_64", 3.2.0-3.7.x as "x64"; aarch64 builds start at 4.0.0.
_TARGETS = {Arch.X86_64: ("x86_64", "x64"), Arch.AARCH64: ("aarch64",)}
_TAG_PREFIX = "Audacity-"


class AudacityProgram(GitHubProgram):
    """Audacity - Multi-track audio editor and recorder."""

    program_name = "audacity"
    github_repo = "audacity/audacity"
    architectures = frozenset(_TARGETS)
    github_tag_templates = (f"{_TAG_PREFIX}{{version}}",)
    github_tag_strip_prefixes = (_TAG_PREFIX,)
    github_canonical_tag_template = f"{_TAG_PREFIX}{{version}}"
    # The AppImage itself is the executable; Audacity takes its arguments as files to open
    binary_files = [Path("audacity")]

    @property
    def link_capabilities(self) -> LinkCapabilities:
        """
        The desktop entry is built at runtime from the configured bin directory.

        Returns
        -------
        LinkCapabilities
            Declarative capabilities with desktop forced on.
        """
        base = super().link_capabilities
        return LinkCapabilities(
            binaries=base.binaries,
            man_pages=base.man_pages,
            desktop=True,
        )

    async def get_latest_version(self) -> str:
        """
        Fetch the latest version from GitHub, stripping the "Audacity-" tag prefix.

        Returns
        -------
        str
            Latest version string.
        """
        async with GitHubFetcher() as fetcher:
            release = await fetcher.get_latest_release(self.github_repo)
        return release.tag_name.removeprefix(_TAG_PREFIX)

    def _select_asset(self, assets: list[Asset]) -> Asset | None:
        """
        Select the AppImage for the install architecture.

        Releases 3.7.x ship one build per Ubuntu base ("x64-20.04", "x64-22.04"); the
        lowest-sorting name wins, which picks the 20.04 build and its older glibc
        baseline. Beta asset names carry a non-numeric version and match no pattern.

        Parameters
        ----------
        assets : list[Asset]
            List of available assets.

        Returns
        -------
        Asset | None
            Selected AppImage asset.
        """
        pattern = re.compile(rf"audacity-linux-[\d.]+-(?:{'|'.join(_TARGETS[self.arch])})(?:-[\d.]+)?\.AppImage")
        matches = [asset for asset in assets if pattern.fullmatch(asset.name) is not None]
        return min(matches, key=lambda asset: asset.name, default=None)

    async def get_install_operations(self, version: str) -> list[InstallOperation]:
        """
        Get installation operations.

        Parameters
        ----------
        version : str
            Version being installed.

        Returns
        -------
        list[InstallOperation]
            Operations to execute.
        """
        asset_url = await get_github_asset_url(self.github_repo, version, self._select_asset)
        tag = self.upstream_tag_for(version)
        icon_url = f"https://raw.githubusercontent.com/{self.github_repo}/{tag}/images/audacity.svg"

        return [
            DownloadFile(asset_url, "audacity"),
            MakeExecutable("audacity"),
            DownloadFile(icon_url, "audacity.svg"),
        ]

    def get_desktop_entry(self) -> dict[str, str] | None:
        """
        Get desktop entry configuration.

        Returns
        -------
        dict[str, str]
            Desktop entry fields for Audacity.
        """
        return {
            "Name": "Audacity",
            "GenericName": "Sound Editor",
            "Comment": "Record and edit audio files",
            "Exec": f"{config.bin_dir / 'audacity'} %U",
            "Terminal": "false",
            "Type": "Application",
            "Icon": str(self.install_dir / "audacity.svg"),
            "Categories": "AudioVideo;Audio;AudioVideoEditing;",
            "MimeType": "application/x-audacity;",
            "StartupNotify": "true",
        }
