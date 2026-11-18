# Rookery

Package manager for third-party dev tools on Linux. Installs, updates, and wires up symlinks, man pages, and desktop entries so you don't have to.

Requires [uv](https://docs.astral.sh/uv/). Rookery needs Python 3.12+, which uv normally provisions for you. The program catalog targets Linux on x86_64 and aarch64.

## Quick start

You don't need to install rookery to use it:

```bash
uvx rookery install nvim
uvx rookery list
```

`uvx rookery` alone prints the available commands. Each invocation runs one command, so `uvx rookery info install gdu` is not valid:

```text
uvx rookery [OPTIONS] COMMAND [ARGS]
```

Two things worth knowing before your first install:

- **uv caches the runner.** Later `uvx rookery` commands reuse the cached copy and start fast. Run `uvx rookery@latest --version` when you want to check for a newer rookery.
- **Programs land in your home directory.** Archive and script programs install under `~/.local/share/rookery-programs` and their commands link into `~/.local/bin`; system-package programs such as netron go through apt. See [Install location and sudo](#install-location-and-sudo).

## How it works

Rookery manages two kinds of program, and the difference shows up in where files land and when sudo is needed.

**Archive and script programs** (most of the catalog):

- The program is downloaded into its own directory under `~/.local/share/rookery-programs/<name>/`
- Commands are exposed by symlinking into `~/.local/bin`; man pages and desktop entries likewise
- Version state lives beside the program in `.rookery-state.json`, with `.version` as the installed marker
- Uninstalling removes that directory and its links

**System-package programs** (currently netron):

- Rookery keeps only metadata under the install root; the payload is installed system-wide by apt
- These need sudo on every install, update, and uninstall, because apt does
- Uninstalling goes through apt

The runner is ephemeral, the managed system is not. Clearing or refreshing uv's rookery cache does not touch installed programs, their state, or their links.

## Choose how to run rookery

| Mode | Command | Best for | Rookery version |
|------|---------|----------|-----------------|
| Cached run | `uvx rookery <cmd>` | normal use | reuses the cached copy, or an installed uv tool if you have one |
| Explicit latest | `uvx rookery@latest <cmd>` | checking for a new release | forces a latest-version check |
| Ignore installed tool | `uvx --isolated rookery <cmd>` | bypassing a persistent install | ignores an installed uv tool; does not refresh the cache |
| Persistent install | `uv tool install rookery` | frequent use, shell completion | `uv tool upgrade rookery` |
| Pinned | `uvx rookery@1.1.0 <cmd>` | scripts and automation | fixed until you edit it |

Isolation and freshness are independent: `--isolated` ignores an installed tool but does not refresh the cache. Use `uvx --isolated rookery@latest` if you want both.

For a persistent install:

```bash
uv tool install rookery
uv tool upgrade rookery
uv tool uninstall rookery
```

A persistent install can also set up shell completion:

```bash
rookery --install-completion
```

Examples below use `uvx rookery`. If you installed rookery persistently, drop the `uvx` and run `rookery` directly.

Two things that sound similar but are not: `rookery update` updates the programs rookery manages, not rookery itself. `rookery pin nvim` pins a managed program; `rookery@0.7.0` pins the runner.

## Install location and sudo

Archive and script programs install under `~/.local/share/rookery-programs`, and their commands, man pages, and desktop entries link into directories under your home. Rookery creates the install root on first use, as you.

Sudo is required for system-package programs such as netron, on every install, update, and removal, because apt needs it. Rookery explains this before prompting.

`ROOKERY_INSTALL_DIR` moves the install root. Choosing and maintaining that location is up to you. If the directory does not exist and you cannot create it yourself, and every existing parent is owned by root and writable only by root (for example `/opt/rookery-programs`), rookery explains the reason, creates the directory with sudo once, and hands ownership to you, so later installs there run as you. A parent controlled by another account makes rookery stop instead. If the root already exists and you cannot write into it, rookery stops: it takes ownership only of a root it created itself, and the final directory is created exclusively, so a root that appeared concurrently is left to whoever made it.

Keep any `ROOKERY_INSTALL_DIR` export in your shell startup. Rookery reads it on every invocation, so setting it for one command leaves later commands looking at a different root.

Linked commands run from the bin directory (`~/.local/bin` by default), so it has to be on your `PATH`. `install`, `update`, and `link` warn when it is missing from `PATH` and print the `export` line to add to your shell startup.

### Programs in another install root

Rookery manages the programs under the current install root. Programs installed under a different root keep working through their links, but `list`, `update`, and `uninstall` see only the current root. `uvx rookery info` reports commands in the bin directory that point into another rookery root.

Commands that create or remove links (`install`, `update`, `uninstall`, `link`, `unlink`, `pin --install`) show the same report and ask for an explicit `y` before continuing. Pass `--allow-foreign-root` to continue after the report without the prompt, for example in scripts. Without a terminal to answer the prompt, the command exits with status 1 and names the flag. The bin directory is shared by every root, so installing or linking one of those programs here repoints its command at the copy in the current root. To manage the other root's programs, set `ROOKERY_INSTALL_DIR` to that root. Commands run with `--no-links`, and commands that touch system-package programs alone, skip the confirmation.

`--no-links` skips creating symlinks, desktop entries, and man page links. The install root and system-package sudo prompts apply either way.

## Supported Programs

Rookery installs the build matching the host architecture, x86_64 or aarch64, as `uname -m` reports it; `ROOKERY_ARCH` overrides the detection. On an architecture outside its Arch cell, a program shows as Unavailable in `uvx rookery list --all`, with the reason beneath the table, and bulk installs skip it. Programs marked "any" are scripts or source builds that run on every architecture.

| Program | Type | Arch | Description |
|---------|------|------|-------------|
| audacity | GitHub AppImage | x86_64, aarch64 | Audio editor and recorder |
| bat | GitHub binary | x86_64, aarch64 | `cat` clone with syntax highlighting |
| blender | Standalone | x86_64 | 3D creation suite |
| clip | Python script | any | Copy text, files, paths, and command output to the clipboard, with an OSC 52 fallback over SSH |
| cuda-run | Shell script | any | Run a command in a throwaway uv environment with a PyPI CUDA toolkit |
| drawio | GitHub AppImage | x86_64, aarch64 | Diagram editor |
| dust | GitHub binary | x86_64, aarch64 | Intuitive `du` alternative |
| dysk | GitHub binary | x86_64, aarch64 | Filesystem information tool |
| eza | GitHub binary | x86_64, aarch64 | Modern `ls` replacement |
| fastfetch | GitHub binary | x86_64, aarch64 | System information tool, plus a `get-distro` helper that prints the OS name (needs `jq`) |
| fasttarutils | Python script | any | Multi-format tar, 7z, and zip compression/extraction (ftar/funtar) with parallel backends |
| fzf | GitHub binary | x86_64, aarch64 | Command-line fuzzy finder |
| gdu | GitHub binary | x86_64, aarch64 | Disk usage analyzer |
| gping | GitHub binary | x86_64, aarch64 | Ping with a graph |
| helm | Standalone | x86_64, aarch64 | Kubernetes package manager |
| hyperfine | GitHub binary | x86_64, aarch64 | Command-line benchmarking tool |
| imcat | GitHub source | any | 24-bit terminal image viewer, compiled from source |
| just | GitHub binary | x86_64, aarch64 | Command runner |
| kpod | Shell script | any | `kubectl` wrappers that resolve a pod by name prefix |
| mc | Standalone | x86_64, aarch64 | MinIO Client for S3-compatible object storage |
| meetrec | Python script | any | Record meeting audio as separate system and microphone Opus tracks plus a mix, via ffmpeg, with an idle warning and auto-stop |
| mtmux | Shell script | any | Attach to or create a tmux session named after the current directory, with the parent path hashed in to keep names unique (needs tmux 3.2+) |
| netron | GitHub .deb | x86_64 | Neural network model viewer |
| nvim | GitHub binary | x86_64, aarch64 | Hyperextensible Vim-based editor |
| storageexplorer | GitHub binary | x86_64 | Azure Storage Explorer |
| tarssh | Shell script | any | Stream a directory/file over SSH via tar pipe |
| yazi | GitHub binary | x86_64, aarch64 | Terminal file manager |

"Type" describes where the program comes from upstream.

## Usage

Inspect what is installed:

```bash
uvx rookery --version           # The rookery version alone, for scripts
uvx rookery list                # Installed programs, versions, pin and link status
uvx rookery list --all          # Adds every other program in the catalog as Available, plus Default and Arch columns
uvx rookery list --all --json   # The same rows as JSON, every column for each program
uvx rookery info                # Health checks (architecture, install root, PATH, shadowed commands, links into other install roots), configuration, and pinned programs; exit 1 on any warning
uvx rookery info --json         # The same report as JSON, with the same exit status
uvx rookery versions nvim       # Available versions (--all, --include-prerelease, --json)
```

Install:

```bash
uvx rookery install nvim          # Latest version
uvx rookery install nvim@0.10.4   # Specific version
uvx rookery install --all         # Everything in the catalog
uvx rookery install --default     # The default set (every program unless it opts out)
uvx rookery install nvim --no-links   # Skip system integration
```

Maintain:

```bash
uvx rookery update              # Update everything installed
uvx rookery update nvim --force # Force reinstall
uvx rookery uninstall nvim
uvx rookery doctor              # Find problems and offer to fix them (see Repair below)
```

Integrate:

```bash
uvx rookery link --all
uvx rookery unlink --all
```

### Versions and pinning

```bash
uvx rookery versions nvim              # List available versions
uvx rookery install nvim@0.10.4 --pin  # Install a specific version and pin it
uvx rookery pin nvim                   # Pin the currently installed version
uvx rookery pin nvim 0.10.4 --install  # Install a version, then pin it
uvx rookery unpin nvim                 # Remove the pin
uvx rookery pins                       # List pinned programs (--json)
```

A pin holds a program at its pinned version: `rookery update` skips pinned programs and reports them. Use `rookery unpin`, or `rookery install <prog>@<version> --pin`, to move a pinned program. `rookery versions` and `rookery install <prog>@<version>` work for GitHub-release programs; programs with a single bundled version (shell scripts) and a few composite sources install the latest only. Each program's listing reaches back to the oldest release rookery's install recipe handles on your architecture, which `rookery versions` prints beneath the table; `install` refuses an older version before downloading anything.

For programs rookery unpacks itself, an install or update builds the new version beside the current one and swaps it in once every step has succeeded, so a failed install leaves the previous version in place and working.

### Repair

```bash
uvx rookery doctor                # List problems, then offer the fixes
uvx rookery doctor just           # Check and repair only these programs
uvx rookery doctor --fix          # Apply every automatic fix without asking
uvx rookery doctor --deep         # Also re-read every installed file instead of trusting unchanged file metadata
uvx rookery doctor --fix --json   # One JSON document on stdout for scripts; progress goes to stderr
```

`doctor` checks the environment (the same checks as `info`), the links and desktop entries of every installed program, its state file, installs interrupted partway through, links left behind by removed programs, and every installed file against the manifest recorded at install. In a terminal it groups the problems by program, asks once to apply the automatic fixes, then asks about each fix that needs a decision. Without a terminal, and with `--json`, it only reports unless `--fix` is given. It exits 1 while any problem remains.

Automatic fixes recreate missing or stale links and desktop entries, finish recovering an interrupted install, remove dangling links into a removed program, repair a state file whose pin is intact, and reinstall a program whose files are missing or modified. A reinstall uses the exact release recorded at install, so a pinned program stays at its pin, and the previous install tree is first copied to the backup directory (`ROOKERY_BACKUP_DIR`). A state file whose pin cannot be recovered, a version that disagrees with the state file, and programs without a recorded baseline wait for your decision. A path held by a file or link that is not rookery's is reported with the command to resolve it by hand.

Every install records `.rookery-manifest.json` beside the program: each file's SHA-256, permissions, and size, plus its modification time, change time, and inode number. A check reads a file only when that metadata moved, so a scan of an unchanged install takes a fraction of a second; `--deep` hashes every file. Programs installed before rookery recorded manifests show as having no integrity baseline; `doctor` offers to reinstall them for a verified baseline or to record their current files. System packages (netron) are checked with `dpkg --verify` instead.

## Configuration

| Variable | Description |
|----------|-------------|
| `ROOKERY_INSTALL_DIR` | Installation directory (default: `~/.local/share/rookery-programs`). A root under a root-owned parent is created once with sudo |
| `ROOKERY_BIN_DIR` | Binary symlink directory (default: `~/.local/bin`). Must be writable by you and on your `PATH` |
| `ROOKERY_DESKTOP_DIR` | Desktop entry directory. Must be writable by you |
| `ROOKERY_MAN_DIR` | Man page directory. Must be writable by you |
| `ROOKERY_TEMP_DIR` | Parent of the private per-install download directories (default: the system temp directory, usually `/tmp`) |
| `ROOKERY_BACKUP_DIR` | Where `doctor` keeps the install trees and state files it replaces (default: `$XDG_STATE_HOME/rookery/doctor-backups`, which is `~/.local/state/rookery/doctor-backups` when `XDG_STATE_HOME` is unset) |
| `ROOKERY_MAX_PARALLEL` | Concurrency limit for batch installs and updates (default: 10) |
| `ROOKERY_ARCH` | Architecture to install builds for: `x86_64` or `aarch64`, also accepting `amd64` and `arm64` (default: detected from the host) |
| `GITHUB_TOKEN` / `GH_TOKEN` | GitHub API token, lifting the anonymous 60 requests/hour limit |

Rookery reads these on every invocation, so put any setting you want to keep in your shell startup rather than passing it to a single command.

The three integration directories must be writable by you. Rookery does not create system-owned integration paths, and it reports a configuration error rather than elevating to write into one. Pointing them at a system location such as `/usr/local/bin` is not supported; use `--no-links` and link manually if you need that.

Set the GitHub token in your shell startup or a credential helper rather than typing it into an interactive shell, where it would be recorded in history:

```bash
# in ~/.bashrc or ~/.zshrc
export GITHUB_TOKEN="..."
```

`uvx rookery info` shows which paths came from the environment and whether a token was found.

## Troubleshooting

### My shell says "command not found" after an install

Run `uvx rookery info`. When it warns that the bin directory is missing from `PATH`, add the `export` line it prints to `~/.bashrc` or `~/.zshrc` and open a new shell. With the default bin directory, that line is:

```bash
export PATH="$HOME/.local/bin:$PATH"
```

When the program was installed with `--no-links`, run `uvx rookery link <program>` to create its command.

### Rookery installed a program, but my shell runs a different one

`Linked` means an entry exists at rookery's integration path. It does not prove that the rookery-managed command is the one your shell resolves. A program installed by your distribution can shadow it:

```bash
$ uvx rookery install gdu
✓ Installed gdu 5.36.1
$ which gdu
/usr/bin/gdu          # the distro copy wins
```

`uvx rookery info` lists the commands linked from the current install root that an earlier `PATH` entry shadows. For a single command, `type -a` shows every candidate plus any alias or shell function:

```bash
type -a gdu
command -v gdu
```

If `/usr/bin` comes before `~/.local/bin` in your `PATH`, put the user directory first and refresh your shell's command cache:

```bash
export PATH="$HOME/.local/bin:$PATH"
hash -r
```

You can always run the rookery copy explicitly with `~/.local/bin/gdu`.

### Rookery asked for sudo and I was only installing a normal program

Expected when `ROOKERY_INSTALL_DIR` points at a root that does not exist yet and that you cannot create yourself, under a root-owned parent such as `/opt`. Rookery creates it once and hands it to you. See [Install location and sudo](#install-location-and-sudo).

If the password is rejected or the prompt times out, the command is safe to rerun.

### Am I running an old rookery?

`uvx rookery` reuses a cached copy. To check and refresh:

```bash
uvx rookery@latest --version   # prints the version that ran
uv tool upgrade rookery        # if you installed it persistently
uv cache clean rookery         # last resort
```

### `list` shows a program as Partial

A link, man page link, or desktop entry of that program is missing. Run `uvx rookery doctor NAME` to see which one and recreate it.

### GitHub rate limiting

Without a token the GitHub API allows 60 requests per hour, which `rookery info` reports. Version listing and installs consume that budget. Set `GITHUB_TOKEN` or `GH_TOKEN` to lift it.

## Development

Preview the repository's default branch without installing anything:

```bash
uvx --from git+https://github.com/belfner/rookery.git rookery info
```

Work on rookery itself:

```bash
git clone https://github.com/belfner/rookery.git
cd rookery
uv sync
uv run rookery info
make check          # lint, format check, typecheck, tests
```

`make test-docker` runs the test suite and a live install of the catalog in an Ubuntu container for each architecture (`make test-docker-x86_64` and `make test-docker-aarch64` run one). The container user has passwordless sudo, so the apt-installed programs and an install root created with sudo get exercised too. Each run downloads every program the architecture supports, about 0.5 GB more on x86_64 for blender and storageexplorer. The architecture foreign to the host runs under qemu emulation, which needs registering once per boot; `docker/test.sh` checks for it and prints the command when it is missing:

```bash
docker run --privileged --rm tonistiigi/binfmt --install arm64   # on an x86_64 host
docker run --privileged --rm tonistiigi/binfmt --install amd64   # on an aarch64 host
```

`make verify-oldest-versions` re-derives `src/rookery/oldest_versions.json`, the oldest release each recipe installs per architecture, by binary-searching each program's releases with real installs into throwaway roots. Both architectures run on one host, since an install unpacks a release without running it. Set `GH_TOKEN` first; a full run makes about 140 installs.

## Adding a Program

Create a `Program` subclass in `src/rookery/programs/`. Programs are discovered automatically at runtime. See `agent_docs/new_program.md` for the template and conventions.

## License

[MIT](https://github.com/belfner/rookery/blob/master/LICENSE)
