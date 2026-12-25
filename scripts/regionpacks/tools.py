"""The tools that build packs, pinned by version and SHA-256, and how files are hashed.

- `planetiler` (https://github.com/onthegomap/planetiler, Apache-2.0) builds a region's tiles from
  its OpenStreetMap extract in the OpenMapTiles schema. The pinned download is its launcher, which
  brings its own Java runtime.
- `versatiles` (https://github.com/versatiles-org/versatiles-rs, MIT) reads a bounding box out of a
  remote planet file over HTTP range requests: the world pack, and the fallback builder.
- `pmtiles` (https://github.com/protomaps/go-pmtiles, BSD-3-Clause) keeps the tiles that touch a
  polygon, and checks archives.
- `duckdb` (https://github.com/duckdb/duckdb, MIT) reads Overture Maps GeoParquet files.

The pinned downloads are Linux x86-64 builds, which is what the workflow's runners are. On another
system, install the same versions yourself and name them in PLANETILER, VERSATILES, PMTILES and DUCKDB.

A tool runs without the GitHub token of the job (GITHUB_TOKEN, GH_TOKEN): none of them needs it.
"""
from __future__ import annotations

import hashlib
import http.client
import os
import platform
import shutil
import subprocess
import tarfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import USER_AGENT

PINNED = {
    "planetiler": {
        "version": "0.11.2",
        "url": "https://github.com/onthegomap/planetiler/releases/download/v0.11.2/planetiler_linux_amd64.tar.gz",
        "sha256": "aef44a2ccc907d0aaf8d39fed80ac03f4d6df142dd3de5a43ba933f3fe252b04",
        "version_args": ("--version",),
    },
    "versatiles": {
        "version": "5.17.1",
        "url": "https://github.com/versatiles-org/versatiles-rs/releases/download/v5.17.1/versatiles-linux-musl-x86_64.tar.gz",
        "sha256": "0c6187536fa9342057cac564f3c3c3faa572e71e05c92e7b1ac0c792e93127a8",
        "version_args": ("--version",),
    },
    "pmtiles": {
        "version": "1.31.2",
        "url": "https://github.com/protomaps/go-pmtiles/releases/download/v1.31.2/go-pmtiles_1.31.2_Linux_x86_64.tar.gz",
        "sha256": "3ed7dbf4ec2e6dfe5e25b6f70d1ffc932729f93c86db353bf514dd71010a312f",
        "version_args": ("version",),
    },
    "duckdb": {
        "version": "2.0.1",
        "url": "https://github.com/duckdb/duckdb/releases/download/v2.0.1/duckdb-cli-linux-amd64.tar.gz",
        "sha256": "b676268be4d39e4e41a904442c9796c9914e645cc085c7505f048f2c992b5eca",
        "version_args": ("--version",),
    },
}


class ToolError(RuntimeError):
    """A tool is missing, is another version, or failed; a download, too.

    `answered` is True when a server answered a download with an error (such as 404): the server
    was reached, and trying again does not help.
    """

    answered = False


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as file:
        for block in iter(lambda: file.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


sleep = time.sleep  # the pause between two tries; a name of its own so tests can replace it


def download(url: str, to: Path, sha256: str | None = None, tries: int = 6, pause: float = 10.0) -> Path:
    """Downloads url to the file, trying for about three minutes; with sha256, a file that differs is refused."""
    for attempt in range(1, tries + 1):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=120) as response, Path(to).open("wb") as out:
                shutil.copyfileobj(response, out)
                announced = response.headers.get("Content-Length")
                if announced is not None and announced.isdigit() and int(announced) != out.tell():
                    raise OSError(f"the download was cut short at {out.tell()} of {announced} bytes")
            break
        except urllib.error.HTTPError as error:
            if error.code in (408, 429) or error.code >= 500:
                if attempt == tries:
                    raise ToolError(f"could not download {url} in {tries} tries: {error}") from error
                print(f"::warning::could not download {url} (try {attempt} of {tries}): {error}", flush=True)
                sleep(min(pause * 2 ** (attempt - 1), 60.0))
                continue
            refused = ToolError(f"{url}: the server answered {error.code} {error.reason}")
            refused.answered = True
            raise refused from error
        except (OSError, http.client.HTTPException) as error:
            if attempt == tries:
                raise ToolError(f"could not download {url} in {tries} tries: {error}") from error
            print(f"::warning::could not download {url} (try {attempt} of {tries}): {error}", flush=True)
            sleep(min(pause * 2 ** (attempt - 1), 60.0))
    if sha256 is not None:
        found = sha256_of(to)
        if found != sha256:
            raise ToolError(f"{url} has SHA-256 {found}, expected {sha256}")
    return Path(to)


# Names a tool never gets from the environment.
WITHHELD = ("GITHUB_TOKEN", "GH_TOKEN")


def tool_environment() -> dict[str, str]:
    return {name: value for name, value in os.environ.items() if name not in WITHHELD}


def run(command: list[str], timeout: float | None = None) -> str:
    """Runs a command and returns what it printed; a failure carries the end of its output."""
    try:
        done = subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=timeout,
                              env=tool_environment())
    except subprocess.TimeoutExpired as error:
        raise ToolError(f"{command[0]} did not end within {timeout:.0f} s") from error
    except OSError as error:
        raise ToolError(f"{command[0]} could not start: {error}") from error
    if done.returncode != 0:
        tail = (done.stdout[-1500:] + "\n" + done.stderr[-1500:]).strip()
        raise ToolError(f"{' '.join(command)} failed with {done.returncode}:\n{tail}")
    return done.stdout + done.stderr


def _checked(name: str, binary: Path) -> Path:
    """The binary, once it has answered with the pinned version."""
    pin = PINNED[name]
    answer = run([str(binary), *pin["version_args"]], timeout=60)
    tokens = answer.replace(",", " ").split()
    if pin["version"] not in tokens and f"v{pin['version']}" not in tokens:
        raise ToolError(f"{binary} is not {name} {pin['version']}: {answer.strip()[:200]}")
    return binary


def tool(name: str, folder: Path) -> Path:
    """The pinned tool: the one named in the environment, or downloaded into the folder."""
    pin = PINNED[name]
    named = os.environ.get(name.upper())
    if named:
        return _checked(name, Path(named))
    home = Path(folder) / f"{name}-{pin['version']}"
    binary = home / name
    if not (home / ".done").exists():
        if (platform.system(), platform.machine()) != ("Linux", "x86_64"):
            raise ToolError(
                f"the pinned {name} is a Linux x86-64 build; install {name} {pin['version']} "
                f"and set {name.upper()} to its path"
            )
        shutil.rmtree(home, ignore_errors=True)
        home.mkdir(parents=True)
        archive = download(pin["url"], home / "download.tar.gz", pin["sha256"])
        with tarfile.open(archive) as tar:
            tar.extractall(home, filter="data")
        archive.unlink()
        binary.chmod(0o755)
        (home / ".done").touch()
    return _checked(name, binary)
