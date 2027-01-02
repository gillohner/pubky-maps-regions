"""GitHub releases over the REST API: find or make a release, list its files, upload one.

Only the standard library is used, so the same code runs in the workflow (with the job's token) and
on the machine that signs (without a token: the repository is public). The token is read from the
environment and never printed.

An upload answers with the file's size and SHA-256 as GitHub stored them (`digest`), which is
compared with the local file, so a pack that changed on its way is noticed at once.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

from . import USER_AGENT

# What a connection that broke raises: socket errors, and http.client's own (a body cut short).
NETWORK_ERRORS = (OSError, http.client.HTTPException)
API = "https://api.github.com"
UPLOADS = "https://uploads.github.com"
# The longest wait for a rate limit to open again; GitHub's limits are per hour.
MAX_RATE_WAIT_SECONDS = 3700.0


class GitHubError(RuntimeError):
    """GitHub refused a request or answered something unexpected."""

    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


def token_from_environment() -> str | None:
    return os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def urllib_transport(method: str, url: str, headers: dict, body, timeout: float, follow_redirects: bool = True):
    """One HTTP request: (status, headers with lower-case names, body). Errors with a status are answers."""
    request = urllib.request.Request(url, data=body, method=method, headers=headers)
    opener = urllib.request.build_opener() if follow_redirects else urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status, {k.lower(): v for k, v in response.headers.items()}, response.read()
    except urllib.error.HTTPError as error:
        with error:
            return error.code, {k.lower(): v for k, v in error.headers.items()}, error.read()


def digest_sha256(asset: dict) -> str | None:
    """The SHA-256 GitHub computed for a release file, or None when it gives none."""
    digest = asset.get("digest")
    if isinstance(digest, str) and digest.startswith("sha256:") and len(digest) == 7 + 64:
        return digest[7:].lower()
    return None


class GitHub:
    def __init__(self, repo: str, token: str | None = None, transport: Callable = urllib_transport,
                 sleep: Callable[[float], None] = time.sleep, now: Callable[[], float] = time.time,
                 log: Callable[[str], None] = print, tries: int = 5):
        if repo.count("/") != 1 or not all(repo.split("/")):
            raise GitHubError(f"not an owner/name repository: {repo!r}")
        self.repo = repo
        self._token = token
        self._transport = transport
        self._sleep = sleep
        self._now = now
        self._log = log
        self._tries = tries

    def _headers(self, extra: dict | None = None) -> dict:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": USER_AGENT,
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        headers.update(extra or {})
        return headers

    def _rate_wait(self, status: int, headers: dict, text: str) -> float | None:
        """How long to wait when the answer is a rate limit, else None."""
        if status not in (403, 429):
            return None
        if "retry-after" in headers:
            try:
                return float(headers["retry-after"]) + 1
            except ValueError:
                return 60.0
        if headers.get("x-ratelimit-remaining") == "0" and headers.get("x-ratelimit-reset", "").isdigit():
            return max(int(headers["x-ratelimit-reset"]) - self._now(), 0) + 5
        if "rate limit" in text.lower():
            return 60.0
        return None

    def request(self, method: str, url: str, body=None, headers: dict | None = None, timeout: float = 120,
                expect: tuple[int, ...] = (200,), reopen: Callable | None = None):
        """One API call, tried again after a network error, a server error or a rate limit."""
        last = ""
        for attempt in range(1, self._tries + 1):
            data = reopen() if reopen is not None else body
            try:
                status, answer_headers, raw = self._transport(method, url, self._headers(headers), data, timeout)
            except NETWORK_ERRORS as error:
                last = f"{type(error).__name__}: {error}"
                wait = 15.0 * attempt
            else:
                text = raw.decode("utf-8", errors="replace")
                if status in expect:
                    return status, (json.loads(text) if text.strip() else None)
                last = f"HTTP {status}: {text[:300]}"
                rate = self._rate_wait(status, answer_headers, text)
                if rate is not None:
                    if rate > MAX_RATE_WAIT_SECONDS:
                        raise GitHubError(f"{method} {url}: rate limited for {rate:.0f} s", status)
                    wait = rate
                elif status >= 500:
                    wait = 15.0 * attempt
                else:
                    raise GitHubError(f"{method} {url}: {last}", status)
            finally:
                if reopen is not None and hasattr(data, "close"):
                    data.close()
            if attempt < self._tries:
                self._log(f"GitHub: {method} {url.split('?')[0]} did not work ({last[:120]}); waiting {wait:.0f} s")
                self._sleep(wait)
        raise GitHubError(f"{method} {url} failed {self._tries} times, last: {last}")

    # Releases

    def release_by_tag(self, tag: str) -> dict | None:
        url = f"{API}/repos/{self.repo}/releases/tags/{urllib.parse.quote(tag, safe='')}"
        status, release = self.request("GET", url, expect=(200, 404))
        return release if status == 200 else None

    def latest_release(self) -> dict | None:
        """The release GitHub calls latest: the newest published one marked so; None when there is none.
        The app's default manifest address (releases/latest/download/regions.json) is its file."""
        status, release = self.request("GET", f"{API}/repos/{self.repo}/releases/latest", expect=(200, 404))
        return release if status == 200 else None

    def recent_releases(self) -> list[dict]:
        """The newest releases of the repository, at most 30."""
        _, releases = self.request("GET", f"{API}/repos/{self.repo}/releases?per_page=30")
        return releases

    def create_release(self, tag: str, target: str, name: str, body: str, prerelease: bool = True) -> dict:
        payload = {"tag_name": tag, "target_commitish": target, "name": name, "body": body,
                   "prerelease": prerelease, "make_latest": "false"}
        _, release = self.request("POST", f"{API}/repos/{self.repo}/releases", json.dumps(payload).encode(),
                                  {"Content-Type": "application/json"}, expect=(201,))
        return release

    def update_release(self, release_id: int, **fields) -> dict:
        _, release = self.request("PATCH", f"{API}/repos/{self.repo}/releases/{release_id}",
                                  json.dumps(fields).encode(), {"Content-Type": "application/json"})
        return release

    def assets(self, release_id: int) -> list[dict]:
        """Every file of a release (the release's own answer holds only some of them)."""
        found: list[dict] = []
        page = 1
        while True:
            _, some = self.request("GET", f"{API}/repos/{self.repo}/releases/{release_id}/assets?per_page=100&page={page}")
            found.extend(some)
            if len(some) < 100:
                return found
            page += 1

    def delete_asset(self, asset_id: int) -> None:
        self.request("DELETE", f"{API}/repos/{self.repo}/releases/assets/{asset_id}", expect=(204, 404))

    # Runs of a workflow

    def run_jobs(self, run_id: int) -> list[dict]:
        """The jobs of a run's latest attempt."""
        _, answer = self.request("GET", f"{API}/repos/{self.repo}/actions/runs/{run_id}/jobs?per_page=100")
        return answer["jobs"]

    def job_log(self, job_id: int) -> str:
        """A job's log. GitHub answers with a redirect to a signed address, which gets no token."""
        url = f"{API}/repos/{self.repo}/actions/jobs/{job_id}/logs"
        status, headers, _ = self._transport("GET", url, self._headers(), None, 120, follow_redirects=False)
        if status != 302 or "location" not in headers:
            raise GitHubError(f"GET {url}: HTTP {status}, no log address", status)
        return fetch(headers["location"], limit=256 << 20).decode("utf-8", errors="replace")

    def rerun_failed_jobs(self, run_id: int) -> None:
        self.request("POST", f"{API}/repos/{self.repo}/actions/runs/{run_id}/rerun-failed-jobs", expect=(201,))

    def delete_named(self, release_id: int, name: str) -> None:
        """Deletes the release's file of this name, if there is one."""
        for old in self.assets(release_id):
            if old.get("name") == name:
                self.delete_asset(old["id"])

    def upload_asset(self, release_id: int, path: Path, sha256: str, content_type: str = "application/octet-stream") -> dict:
        """Uploads a file to a release, replacing one of the same name, and checks what GitHub stored."""
        path = Path(path)
        size = path.stat().st_size
        url = f"{UPLOADS}/repos/{self.repo}/releases/{release_id}/assets?name={urllib.parse.quote(path.name, safe='')}"
        headers = {"Content-Type": content_type, "Content-Length": str(size)}
        last = ""
        tries = 3
        for attempt in range(1, tries + 1):
            try:
                status, asset = self.request("POST", url, headers=headers, timeout=3600, expect=(201, 422),
                                             reopen=lambda: path.open("rb"))
            except GitHubError as error:
                last = str(error)
                status, asset = 0, None
            if status == 201:
                stored = digest_sha256(asset)
                if asset.get("size") == size and stored in (None, sha256) and asset.get("state") == "uploaded":
                    return asset
                last = f"GitHub stored {asset.get('size')} bytes, sha256 {stored}, state {asset.get('state')}"
            elif status == 422:
                last = "a file of that name is already there"
            # Clear the name for the next try. After the last try, only what this upload left is
            # deleted: a file that is not the local one, or the empty file of a broken upload.
            try:
                if status == 201:
                    self.delete_asset(asset["id"])
                elif attempt < tries or status == 0:
                    self.delete_named(release_id, path.name)
            except GitHubError as error:
                if attempt < tries:
                    last = f"{last}; and the file could not be deleted: {error}"
            if attempt < tries:
                self._log(f"GitHub: upload of {path.name} did not work ({last[:160]}); trying again")
                if status != 422:
                    self._sleep(10.0 * attempt)
        raise GitHubError(f"upload of {path.name} failed {tries} times, last: {last}")


def _open(url: str, tries: int, sleep: Callable[[float], None], use: Callable):
    for attempt in range(1, tries + 1):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=120) as response:
                return use(response)
        except NETWORK_ERRORS as error:
            if attempt == tries:
                raise GitHubError(f"could not download {url}: {error}") from error
            sleep(10.0 * attempt)


def fetch(url: str, limit: int = 64 << 20, tries: int = 4, sleep: Callable[[float], None] = time.sleep) -> bytes:
    """The bytes at a public URL; more than `limit` is refused."""

    def use(response) -> bytes:
        data = response.read(limit + 1)
        if len(data) > limit:
            raise GitHubError(f"{url} is larger than {limit} bytes")
        return data

    return _open(url, tries, sleep, use)


def hash_url(url: str, tries: int = 4, sleep: Callable[[float], None] = time.sleep) -> tuple[int, str]:
    """Size and SHA-256 of what a public URL serves, read without keeping it."""

    def use(response) -> tuple[int, str]:
        digest, size = hashlib.sha256(), 0
        for block in iter(lambda: response.read(1 << 20), b""):
            digest.update(block)
            size += len(block)
        announced = response.headers.get("Content-Length")
        if announced is not None and announced.isdigit() and int(announced) != size:
            raise http.client.IncompleteRead(b"", int(announced) - size)  # cut short: try again
        return size, digest.hexdigest()

    return _open(url, tries, sleep, use)
