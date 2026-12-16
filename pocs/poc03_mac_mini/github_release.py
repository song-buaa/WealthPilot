"""Install an exact main commit whose Git tree passed the merged PR check.

Public GitHub/PyPI downloads only; no runtime key, database or account access.
Installation does not switch the active version or start launchd services.
"""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import tempfile
from urllib.parse import urlparse
from urllib.request import Request, getproxies, urlopen

from common import GIT, check_revision, digest, private_dir, private_json, require, run, write_json
from deploy import TUNNEL_SHA, check_install_host, extract_tunnel, install_environment

REPOSITORY = "song-buaa/WealthPilot"
REMOTE = "https://github.com/" + REPOSITORY + ".git"
TUNNEL_URL = "https://github.com/openai/tunnel-client/releases/download/v0.0.16/tunnel-client-v0.0.16-darwin-arm64.zip"


def get_json(url):
    request = Request(url, headers={"User-Agent": "WealthPilot-PoC03", "Accept": "application/json"})
    with urlopen(request, timeout=30) as response:
        return json.load(response)


def release_validation_evidence(revision, tree, fetch=get_json):
    require(re.fullmatch(r"[0-9a-f]{40}", revision) is not None, "FULL_GIT_SHA_REQUIRED")
    require(re.fullmatch(r"[0-9a-f]{40}", tree) is not None, "FULL_GIT_TREE_REQUIRED")
    api = f"https://api.github.com/repos/{REPOSITORY}"
    associated = fetch(f"{api}/commits/{revision}/pulls?per_page=100")
    require(len(associated) < 100, "RELEASE_PR_PAGINATION_LIMIT")
    matches = [pr for pr in associated if pr.get("merge_commit_sha") == revision
               and pr.get("merged_at") and pr.get("base", {}).get("ref") == "main"
               and (pr.get("base", {}).get("repo") or {}).get("full_name") == REPOSITORY
               and (pr.get("head", {}).get("repo") or {}).get("full_name") == REPOSITORY]
    require(len(matches) == 1, "UNIQUE_MERGED_RELEASE_PR_REQUIRED")
    pr = matches[0]
    candidate = pr["head"]["sha"]
    require(re.fullmatch(r"[0-9a-f]{40}", candidate) is not None, "FULL_GIT_SHA_REQUIRED")
    runs = fetch(f"{api}/actions/workflows/ci.yml/runs?event=pull_request&head_sha={candidate}&per_page=100")
    require(runs["total_count"] <= 100, "RELEASE_RUN_PAGINATION_LIMIT")
    matches = [run for run in runs["workflow_runs"] if run.get("event") == "pull_request"
               and run.get("head_sha") == candidate and run.get("path") == ".github/workflows/ci.yml"
               and run.get("head_branch") == pr["head"]["ref"]
               and (run.get("repository") or {}).get("full_name") == REPOSITORY
               and (run.get("head_repository") or {}).get("full_name") == REPOSITORY
               and (not run.get("pull_requests") or any(p.get("number") == pr["number"] for p in run["pull_requests"]))]
    require(bool(matches), "RELEASE_VALIDATION_RUN_MISSING")
    latest = max(matches, key=lambda run: run["id"])
    require(latest.get("status") == "completed" and latest.get("conclusion") == "success",
            "RELEASE_VALIDATION_NOT_GREEN")
    run_id, attempt = latest["id"], latest["run_attempt"]
    jobs = fetch(f"{api}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100")
    require(jobs["total_count"] <= 100, "RELEASE_JOB_PAGINATION_LIMIT")
    checks = [job for job in jobs["jobs"] if job.get("name") == "Release validation"]
    require(len(checks) == 1 and checks[0].get("status") == "completed"
            and checks[0].get("conclusion") == "success", "RELEASE_VALIDATION_JOB_NOT_GREEN")
    check = checks[0]
    markers = [step for step in check.get("steps", []) if step.get("name", "").startswith("Validated ")]
    require(len(markers) == 1 and markers[0].get("status") == "completed"
            and markers[0].get("conclusion") == "success"
            and markers[0]["name"] == f"Validated {candidate} tree {tree}", "RELEASE_VALIDATED_TREE_MISMATCH")
    return {"revision": revision, "tree": tree, "candidate": candidate, "pr": pr["number"],
            "run_id": run_id, "run_attempt": attempt, "url": latest["html_url"],
            "check_id": check["id"], "conclusion": "success"}


def download(url, destination, sha):
    parsed = urlparse(url)
    require(parsed.scheme == "https" and parsed.hostname in ("github.com", "files.pythonhosted.org")
            and parsed.username is None, "UNTRUSTED_ASSET_URL")
    destination = Path(destination)
    if destination.exists():
        require(digest(destination) == sha, "CACHED_ASSET_DIGEST_MISMATCH")
        return
    fd, name = tempfile.mkstemp(dir=destination.parent)
    try:
        with os.fdopen(fd, "wb") as output, urlopen(Request(url, headers={"User-Agent": "WealthPilot-PoC03"}), timeout=30) as response:
            shutil.copyfileobj(response, output)
        require(digest(name) == sha, "DOWNLOADED_ASSET_DIGEST_MISMATCH")
        os.replace(name, destination)
    finally:
        Path(name).unlink(missing_ok=True)


def stage_assets(code, directory, fetch=get_json, transfer=download, *, cache=None, prior_wheels=None):
    directory = Path(directory); directory.mkdir(mode=0o700)
    wheels = directory / "wheels"; wheels.mkdir(mode=0o700)
    tools = Path(code) / "pocs/poc03_mac_mini"
    records = json.loads((tools / "evidence/arm-wheel-assets.json").read_text())["wheels"]
    web_assets = tools / "evidence/arm-web-wheel-assets.json"
    if web_assets.is_file():
        records += json.loads(web_assets.read_text())["wheels"]
    for record in records:
        name, sha = record["filename"], record["sha256"]
        require(Path(name).name == name and name.endswith(".whl"), "ASSET_FILENAME_INVALID")
        require(re.fullmatch(r"[0-9a-f]{64}", sha) is not None, "ASSET_DIGEST_INVALID")
        target = wheels / name
        vendored = tools / "vendor" / name
        if vendored.is_file():
            require(name == "tigeropen-3.5.8-py3-none-any.whl" and digest(vendored) == sha, "VENDORED_WHEEL_DIGEST_MISMATCH")
            shutil.copyfile(vendored, target)
            continue
        cached = cache / sha if cache is not None else target
        prior = prior_wheels / name if prior_wheels is not None else None
        if cache is not None and not cached.exists() and prior is not None and prior.is_file():
            with tempfile.NamedTemporaryFile(dir=cache) as seed:
                shutil.copyfile(prior, seed.name)
                if digest(seed.name) == sha:
                    os.link(seed.name, cached)
        if cached.is_file() and digest(cached) == sha:
            shutil.copyfile(cached, target)
            continue
        project, version = name.split("-")[:2]
        payload = fetch(f"https://pypi.org/pypi/{project}/{version}/json")
        urls = [item for item in payload["urls"] if item["filename"] == name and item["digests"]["sha256"] == sha]
        require(len(urls) == 1, "PINNED_PYPI_WHEEL_UNAVAILABLE")
        transfer(urls[0]["url"], cached, sha)
        require(digest(cached) == sha, "STAGED_WHEEL_DIGEST_MISMATCH")
        if cache is not None:
            shutil.copyfile(cached, target)
    tunnel = directory / "tunnel-client-darwin-arm64.zip"
    cached_tunnel = cache / TUNNEL_SHA if cache is not None else tunnel
    transfer(TUNNEL_URL, cached_tunnel, TUNNEL_SHA)
    if cache is not None:
        shutil.copyfile(cached_tunnel, tunnel)
    require(digest(tunnel) == TUNNEL_SHA, "OFFICIAL_TUNNEL_DIGEST_MISMATCH")
    return wheels, tunnel


def owned_private_dir(path):
    directory = private_dir(path)
    require(directory.stat().st_uid == os.geteuid(), "INSTALL_CACHE_OWNER_MISMATCH")
    return directory


@contextmanager
def cache_lock(cache):
    fd = os.open(cache / ".install.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def cached_environment(cache, role, python, wheels, lock, python_identity):
    evidence = {"role": role, "lock_sha256": digest(lock), "python": python_identity}
    key = hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()
    container = owned_private_dir(cache / key)
    recorded = container / "ready.json"
    environment = container / "venv"
    reused = recorded.exists()
    if reused:
        require(private_json(recorded) == evidence and environment.is_dir() and not environment.is_symlink(),
                "ENVIRONMENT_CACHE_IDENTITY_MISMATCH")
    else:
        # Only a complete installation is referenced by any release.
        if environment.exists():
            require(not environment.is_symlink(), "ENVIRONMENT_CACHE_IDENTITY_MISMATCH")
            shutil.rmtree(environment)
        install_environment(python, environment, wheels, lock)
        write_json(recorded, evidence)
    if reused:
        run([environment / "bin/python", "-m", "pip", "check"])
    return environment, reused


def install_github(root, revision, python, *, evidence_reader=None):
    require(re.fullmatch(r"[0-9a-f]{40}", revision) is not None, "FULL_GIT_SHA_REQUIRED")
    check_install_host(root, python)
    with tempfile.TemporaryDirectory(prefix="github-install-", dir=root / "run") as temporary:
        staging = Path(temporary)
        code = staging / "code"
        # The standard library already uses the approved macOS proxy for public
        # API and asset requests. Let Git use the same HTTPS route for this clone.
        git_env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
        https_proxy = getproxies().get("https")
        if https_proxy and not any(name in git_env for name in ("https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY")):
            git_env["https_proxy"] = https_proxy
        run([GIT, "clone", "--no-checkout", "--branch", "main", REMOTE, code], env=git_env, timeout=120)
        run([GIT, "merge-base", "--is-ancestor", revision, "origin/main"], cwd=code)
        run([GIT, "checkout", "--detach", revision], cwd=code)
        check_revision(code, revision)
        tree = run([GIT, "rev-parse", "HEAD^{tree}"], cwd=code).stdout.strip()
        evidence = (evidence_reader or release_validation_evidence)(revision, tree)
        require(evidence.get("revision") == revision and evidence.get("tree") == tree
                and evidence.get("conclusion") == "success", "RELEASE_VALIDATED_TREE_MISMATCH")

        cache = owned_private_dir(root / "release-dependencies")
        with cache_lock(cache):
            assets = owned_private_dir(cache / "assets")
            environments = owned_private_dir(cache / "envs")
            python_path = Path(python).resolve(strict=True)
            python_identity = {"path": str(python_path), "sha256": digest(python_path),
                               "version": run([python, "--version"]).stdout.strip()}
            release = root / "releases" / revision
            require(not release.exists(), "RELEASE_ALREADY_EXISTS")
            current = (root / "current").resolve()
            prior_wheels = current / "wheels" if current.parent == release.parent.resolve() else None
            wheels, tunnel = stage_assets(code, staging / "assets", cache=assets, prior_wheels=prior_wheels)
            locks = code / "pocs/poc03_mac_mini/locks"
            roles = ["mcp", "business"]
            if (locks / "web.txt").is_file():
                roles.append("web")
            reused_roles = []
            release.mkdir(mode=0o700)
            try:
                (release / "envs").mkdir(mode=0o700)
                for role in roles:
                    environment, reused = cached_environment(
                        environments, role, python, wheels, locks / f"{role}.txt", python_identity
                    )
                    (release / "envs" / role).symlink_to(environment, target_is_directory=True)
                    if reused:
                        reused_roles.append(role)
                extract_tunnel(release, tunnel)
                code.rename(release / "code")
                wheels.rename(release / "wheels")
                check_revision(release / "code", revision)
                baseline = release / "code/pocs/poc03_mac_mini/evidence/baseline-inventory.json"
                write_json(release / "installed.json", {
                    "revision": revision, "package_verified": True, "dependencies_hash_checked": True,
                    "environments": roles, "source_main": json.loads(baseline.read_text())["main"],
                })
                write_json(release / "github-install.json", {
                    "source": REMOTE, "main_ancestor": True, "ci": evidence, "reused_environments": reused_roles,
                })
            except BaseException:
                shutil.rmtree(release)
                raise
    return release
