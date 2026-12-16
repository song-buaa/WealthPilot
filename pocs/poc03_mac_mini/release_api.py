"""GitHub evidence transport for the root-owned Mini deployment tool."""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
import re
import stat
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

API = "https://api.github.com/repos/song-buaa/WealthPilot"
CACHE_TTL = 3600
CACHE_BYTES = 2 * 1024 * 1024
JOB_PATH = re.compile(r"/repos/song-buaa/WealthPilot/actions/runs/[0-9]+/attempts/[0-9]+/jobs")


class Retryable(ValueError):
    def __init__(self, reason, seconds):
        super().__init__(reason)
        self.seconds = seconds


class NoRedirect(HTTPRedirectHandler):
    # Never forward a bearer token, even if GitHub returns a redirect.
    def redirect_request(self, *args, **kwargs):
        return None


def number(headers, key):
    value = headers.get(key, "")
    return int(value) if re.fullmatch(r"[0-9]{1,12}", value) else None


def classify(status, headers, body, now):
    retry = number(headers, "Retry-After")
    if status in (403, 429):
        if headers.get("X-RateLimit-Remaining") == "0":
            reset = number(headers, "X-RateLimit-Reset")
            delay = max(1, reset - now + 1) if reset is not None else 60
            return Retryable("GITHUB_PRIMARY_RATE_LIMIT", max(retry or 0, delay))
        if status == 429 or retry is not None or b"secondary rate limit" in body.lower():
            return Retryable("GITHUB_SECONDARY_RATE_LIMIT", max(60, retry or 0))
        return ValueError("GITHUB_PERMISSION_DENIED")
    if status == 401:
        return ValueError("GITHUB_CREDENTIAL_REJECTED")
    if status == 404:
        return ValueError("GITHUB_RESOURCE_MISSING_OR_NOT_AUTHORIZED")
    if status in (500, 502, 503, 504):
        return Retryable("GITHUB_UPSTREAM_UNAVAILABLE", max(3, retry or 0))
    return ValueError("GITHUB_UNEXPECTED_HTTP_STATUS")


def credential(directory):
    path = directory / "github-release.token"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise ValueError("GITHUB_RELEASE_CREDENTIAL_MISSING") from None
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if (info.st_uid != 0 or not stat.S_ISREG(info.st_mode)
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            raise ValueError("GITHUB_RELEASE_CREDENTIAL_UNSAFE")
        raw = handle.read(1024).strip()
    if not re.fullmatch(rb"github_pat_[A-Za-z0-9_]{20,250}", raw):
        raise ValueError("GITHUB_RELEASE_CREDENTIAL_INVALID")
    return raw.decode("ascii")


class GitHub:
    def __init__(self, directory):
        self.directory = directory
        self.token = credential(directory)
        self.opener = build_opener(ProxyHandler({}), NoRedirect())
        self.requests = 0
        self.quota = {}
        self.revalidated = 0

    def cache_path(self, url):
        # Fixed space regardless of the number of releases.
        slot = hashlib.sha256(url.encode()).digest()[0] % 8
        return self.directory / f"github-jobs-cache-{slot}.json"

    def cached(self, url):
        try:
            with self.cache_path(url).open("rb") as handle:
                entry = json.loads(handle.read(CACHE_BYTES + 1))
            if (entry["url"] == url and 0 <= time.time() - entry["saved_at"] < CACHE_TTL
                    and re.fullmatch(r'(?:W/)?"[a-fA-F0-9]+"', entry["etag"])
                    and hashlib.sha256(entry["body"].encode()).hexdigest() == entry["sha256"]):
                return entry
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
        return None

    def remember(self, url, etag, document):
        if not re.fullmatch(r'(?:W/)?"[a-fA-F0-9]+"', etag):
            return
        body = json.dumps(document, separators=(",", ":"))
        envelope = json.dumps({"url": url, "etag": etag, "body": body, "saved_at": time.time(),
                               "sha256": hashlib.sha256(body.encode()).hexdigest()}).encode()
        if len(envelope) > CACHE_BYTES:
            return
        with tempfile.NamedTemporaryFile(dir=self.directory, delete=False) as handle:
            try:
                handle.write(envelope)
                handle.flush()
                os.replace(handle.name, self.cache_path(url))
            finally:
                if os.path.exists(handle.name):
                    os.unlink(handle.name)

    def update_quota(self, headers):
        self.quota = {field: number(headers, "X-RateLimit-" + field)
                      for field in ("Limit", "Remaining", "Reset")}
        if self.quota["Limit"] is None or self.quota["Limit"] <= 60:
            raise ValueError("GITHUB_AUTHENTICATED_QUOTA_NOT_CONFIRMED")

    @contextmanager
    def throttle(self):
        # Separate from the cutover and writers' locks. Only one request at once.
        path = self.directory / "github-api.lock"
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "r+", encoding="ascii") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            raw = handle.read(64)
            if raw and not re.fullmatch(r"[0-9]{1,12}", raw):
                raise ValueError("GITHUB_RATE_STATE_INVALID")
            wait = int(raw or "0") - time.time()
            if wait > 0:
                raise Retryable("GITHUB_RATE_COOLDOWN", wait)
            try:
                yield
            except Retryable as exc:
                if exc.args[0] in {"GITHUB_PRIMARY_RATE_LIMIT", "GITHUB_SECONDARY_RATE_LIMIT"}:
                    handle.seek(0)
                    handle.write(str(int(time.time() + exc.seconds + 1)))
                    handle.truncate()
                    handle.flush()
                    os.fsync(handle.fileno())
                raise

    def fetch(self, url):
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or parsed.netloc != "api.github.com"
                or not parsed.path.startswith("/repos/song-buaa/WealthPilot/")
                or parsed.fragment):
            raise ValueError("GITHUB_ENDPOINT_REFUSED")
        request = Request(url, headers={
            "Accept": "application/vnd.github+json",
            "Authorization": "Bearer " + self.token,
            "User-Agent": "WealthPilot-Mini-Release",
        })
        with self.throttle():
            cacheable = JOB_PATH.fullmatch(parsed.path)
            cached = self.cached(url) if cacheable else None
            if cached:
                request.add_header("If-None-Match", cached["etag"])
            self.requests += 1
            try:
                with self.opener.open(request, timeout=14) as response:
                    self.update_quota(response.headers)
                    document = json.load(response)
                    if cacheable:
                        self.remember(url, response.headers.get("ETag", ""), document)
                    return document
            except HTTPError as exc:
                with exc:
                    if exc.code == 304 and cached:
                        self.update_quota(exc.headers)
                        self.revalidated += 1
                        return json.loads(cached["body"])
                    raise classify(exc.code, exc.headers, exc.read(4096), time.time()) from None
            except (URLError, TimeoutError, ConnectionError):
                raise Retryable("GITHUB_NETWORK_UNAVAILABLE", 3) from None


def recover(operation, *, still_valid=lambda: None, wait_budget=3650, attempts=4):
    deadline = time.monotonic() + wait_budget
    for attempt in range(attempts):
        still_valid()
        try:
            return operation()
        except Retryable as exc:
            delay = exc.seconds
            if str(exc) in {"GITHUB_SECONDARY_RATE_LIMIT", "GITHUB_NETWORK_UNAVAILABLE",
                            "GITHUB_UPSTREAM_UNAVAILABLE"}:
                delay *= 2 ** attempt
            if attempt + 1 == attempts or time.monotonic() + delay >= deadline:
                raise
            time.sleep(delay)
