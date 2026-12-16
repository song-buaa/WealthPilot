"""GitHub deployment guards with fake API/assets and disposable local Git only."""
import json
from pathlib import Path
import subprocess
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common
import github_release as release

SHA = "a" * 40


def test_short_sha_and_branch_ref_refused():
    for revision in ("main", "a" * 7, "../outside"):
        with pytest.raises(ValueError, match="FULL_GIT_SHA"):
            release.release_validation_evidence(revision, "c" * 40, lambda _: pytest.fail("no API call"))


def test_bad_cached_asset_refused_without_network(tmp_path):
    target = tmp_path / "asset"; target.write_bytes(b"keep")
    with pytest.raises(ValueError, match="CACHED_ASSET"):
        release.download("https://files.pythonhosted.org/fixture", target, "a" * 64)
    assert target.read_bytes() == b"keep"


def test_token_url_and_non_https_refused(tmp_path):
    for url in ("http://github.com/file", "https://token@github.com/file", "https://example.invalid/file"):
        with pytest.raises(ValueError, match="UNTRUSTED_ASSET_URL"):
            release.download(url, tmp_path / "asset", "a" * 64)


def test_vendored_tiger_wheel_matches_stage1_asset_digest():
    tools = Path(__file__).resolve().parent
    wheel = tools / "vendor/tigeropen-3.5.8-py3-none-any.whl"
    records = json.loads((tools / "evidence/arm-wheel-assets.json").read_text())["wheels"]
    expected = next(r["sha256"] for r in records if r["filename"] == wheel.name)
    assert common.digest(wheel) == expected


def test_unmerged_git_commit_refused_before_assets_or_installer(tmp_path, monkeypatch):
    source = tmp_path / "source"; source.mkdir()
    common.run([common.GIT, "init", "-b", "main", source])
    def commit(value):
        (source / "fixture").write_text(value)
        common.run([common.GIT, "add", "fixture"], cwd=source)
        common.run([common.GIT, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", value], cwd=source)
        return common.run([common.GIT, "rev-parse", "HEAD"], cwd=source).stdout.strip()
    commit("base"); common.run([common.GIT, "switch", "-c", "unmerged"], cwd=source)
    unmerged = commit("candidate"); common.run([common.GIT, "switch", "main"], cwd=source)
    root = tmp_path / "prod"; (root / "run").mkdir(parents=True)
    monkeypatch.setattr(release, "check_install_host", lambda *_: None)
    monkeypatch.setattr(release, "release_validation_evidence", lambda *_: pytest.fail("unmerged evidence lookup"))
    def local_git(argv, **kwargs):
        return common.run([str(source) if str(arg) == release.REMOTE else arg for arg in argv], **kwargs)
    monkeypatch.setattr(release, "run", local_git)
    monkeypatch.setattr(release, "stage_assets", lambda *a: pytest.fail("unmerged asset download"))
    with pytest.raises(subprocess.CalledProcessError):
        release.install_github(root, unmerged, sys.executable)
    assert not list((root / "run").iterdir())


def test_install_verifies_checkout_and_reuses_unchanged_environments(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    common.run([common.GIT, "init", "-b", "main", source])
    tools = source / "pocs/poc03_mac_mini"
    (tools / "locks").mkdir(parents=True)
    (tools / "evidence").mkdir()
    (tools / "evidence/baseline-inventory.json").write_text('{"main": "fixture"}')
    for name in ("mcp", "business"):
        (tools / f"locks/{name}.txt").write_text(f"fixture-{name}")
    revisions = []
    trees = {}
    for version in ("old", "new"):
        (source / "fixture").write_text(version)
        common.run([common.GIT, "add", "."], cwd=source)
        common.run([common.GIT, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "commit", "-m", version], cwd=source)
        revision = common.run([common.GIT, "rev-parse", "HEAD"], cwd=source).stdout.strip()
        revisions.append(revision)
        trees[revision] = common.run([common.GIT, "rev-parse", "HEAD^{tree}"], cwd=source).stdout.strip()
    root = tmp_path / "prod"
    (root / "run").mkdir(parents=True)
    (root / "releases").mkdir()
    for name in ("data", "runtime-key", "current"):
        (root / name).write_text("preserved fixture")

    def local_git(argv, **kwargs):
        if argv[-3:] == ["-m", "pip", "check"]:
            assert argv[0].is_file()
            return None
        return common.run([str(source) if str(arg) == release.REMOTE else arg for arg in argv], **kwargs)

    def validate(sha, tree):
        assert tree == trees[sha]
        return {"revision": sha, "tree": tree, "conclusion": "success"}

    def stage(code, directory, *, cache, prior_wheels):
        directory.mkdir()
        (directory / "wheels").mkdir()
        return directory / "wheels", directory / "tunnel"

    installed_roles = []

    def install_environment(python, environment, wheels, lock):
        installed_roles.append(lock.stem)
        (environment / "bin").mkdir(parents=True)
        (environment / "bin/python").touch()

    monkeypatch.setattr(release, "check_install_host", lambda *_: None)
    monkeypatch.setattr(release, "release_validation_evidence", validate)
    monkeypatch.setattr(release, "run", local_git)
    monkeypatch.setattr(release, "stage_assets", stage)
    monkeypatch.setattr(release, "extract_tunnel", lambda *_: None)
    monkeypatch.setattr(release, "install_environment", install_environment)
    first, second = [release.install_github(root, revision, sys.executable) for revision in revisions]
    assert installed_roles == ["mcp", "business"]
    assert json.loads((first / "github-install.json").read_text())["reused_environments"] == []
    assert json.loads((second / "github-install.json").read_text())["reused_environments"] == ["mcp", "business"]
    assert (first / "envs/mcp").resolve() == (second / "envs/mcp").resolve()
    assert all((root / name).read_text() == "preserved fixture" for name in ("data", "runtime-key", "current"))
    assert not list((root / "run").iterdir())


TREE = "c" * 40
CANDIDATE = "b" * 40


def release_api():
    repo = {"full_name": release.REPOSITORY}
    pr = {"number": 9, "merged_at": "2026-12-01T12:00:00Z", "merge_commit_sha": SHA,
          "head": {"repo": repo, "sha": CANDIDATE, "ref": "codex/fixture"}, "base": {"repo": repo, "ref": "main"}}
    run = {"id": 123, "run_attempt": 2, "status": "completed", "conclusion": "success",
           "head_sha": CANDIDATE, "head_branch": "codex/fixture", "path": ".github/workflows/ci.yml", "event": "pull_request",
           "repository": repo, "head_repository": repo, "pull_requests": [],
           "html_url": "https://github.com/fixture/run/123"}
    job = {"id": 456, "name": "Release validation", "status": "completed", "conclusion": "success",
           "steps": [{"name": f"Validated {CANDIDATE} tree {TREE}", "status": "completed", "conclusion": "success"}]}
    endpoints = {
        f"/commits/{SHA}/pulls?per_page=100": [pr],
        f"/actions/workflows/ci.yml/runs?event=pull_request&head_sha={CANDIDATE}&per_page=100":
            {"total_count": 1, "workflow_runs": [run]},
        "/actions/runs/123/attempts/2/jobs?per_page=100": {"total_count": 1, "jobs": [job]},
    }

    def fetch(url):
        return endpoints[url.removeprefix(f"https://api.github.com/repos/{release.REPOSITORY}")]

    return fetch, pr, run, job


def test_same_tree_accepts_rebased_merge_commit():
    fetch, _, _, _ = release_api()
    evidence = release.release_validation_evidence(SHA, TREE, fetch)
    assert (evidence["revision"], evidence["candidate"], evidence["tree"], evidence["run_attempt"]) == (
        SHA, CANDIDATE, TREE, 2
    )


def test_same_tree_rejects_other_tree_or_absent_marker():
    fetch, _, _, job = release_api()
    with pytest.raises(ValueError, match="VALIDATED_TREE_MISMATCH"):
        release.release_validation_evidence(SHA, "d" * 40, fetch)
    job["steps"].clear()
    with pytest.raises(ValueError, match="VALIDATED_TREE_MISMATCH"):
        release.release_validation_evidence(SHA, TREE, fetch)


@pytest.mark.parametrize("field,value,expected", [
    ("path", ".github/workflows/unrelated.yml", "RUN_MISSING"),
    ("head_branch", "codex/unrelated", "RUN_MISSING"),
    ("event", "push", "RUN_MISSING"),
    ("head_repository", {"full_name": "fork/fake"}, "RUN_MISSING"),
    ("pull_requests", [{"number": 10}], "RUN_MISSING"),
    ("conclusion", "failure", "NOT_GREEN"),
    ("status", "in_progress", "NOT_GREEN"),
])
def test_only_current_trusted_pr_workflow_run_accepted(field, value, expected):
    fetch, _, run, _ = release_api()
    run[field] = value
    with pytest.raises(ValueError, match=expected):
        release.release_validation_evidence(SHA, TREE, fetch)


@pytest.mark.parametrize("field,value", [("merge_commit_sha", "f" * 40), ("merged_at", None)])
def test_requires_associated_merged_main_pull_request(field, value):
    fetch, pr, _, _ = release_api()
    pr[field] = value
    with pytest.raises(ValueError, match="UNIQUE_MERGED_RELEASE_PR_REQUIRED"):
        release.release_validation_evidence(SHA, TREE, fetch)


def test_protected_api_revalidates_exact_jobs_and_ignores_untrusted_cache(tmp_path, monkeypatch):
    from io import BytesIO
    from types import SimpleNamespace
    from urllib.error import HTTPError

    import release_api as api

    monkeypatch.setattr(api, "credential", lambda _: "synthetic-secret")
    client = api.GitHub(tmp_path)
    url = api.API + "/actions/runs/101/attempts/1/jobs?per_page=100"
    next_attempt = url.replace("/attempts/1/", "/attempts/2/")
    quota = {"X-RateLimit-Limit": "5000", "X-RateLimit-Remaining": "4996", "ETag": '"abcd"'}
    observed = []

    def reply(request, **_kwargs):
        assert request.get_header("Authorization") == "Bearer synthetic-secret"
        etag = request.get_header("If-none-match")
        observed.append(etag)
        if etag:
            raise HTTPError(request.full_url, 304, "", quota, BytesIO())
        response = BytesIO(b'{"jobs":[{"id":1}]}')
        response.headers = quota
        return response

    client.opener = SimpleNamespace(open=reply)
    assert client.fetch(url) == client.fetch(url)
    assert client.revalidated == 1
    assert client.fetch(next_attempt) == {"jobs": [{"id": 1}]}
    client.cache_path(url).write_text('{"body":"invalid"}')
    assert client.fetch(url) == {"jobs": [{"id": 1}]}
    monkeypatch.setattr(api, "CACHE_TTL", 0)
    assert client.fetch(url) == {"jobs": [{"id": 1}]}
    assert observed == [None, '"abcd"', None, None, None]
    with pytest.raises(ValueError, match="GITHUB_ENDPOINT_REFUSED"):
        client.fetch("https://api.github.com.example/repos/song-buaa/WealthPilot/x")


def test_release_limit_recovery_rechecks_and_stops_when_predecessor_changes(monkeypatch):
    import release_api as api

    assert api.classify(403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "121",
                              "Retry-After": "30"}, b"", 100).seconds == 30
    assert api.classify(429, {}, b"", 100).seconds == 60
    assert api.classify(403, {}, b"Secondary rate limit", 100).seconds == 60
    assert str(api.classify(401, {}, b"", 100)) == "GITHUB_CREDENTIAL_REJECTED"
    assert str(api.classify(403, {}, b"", 100)) == "GITHUB_PERMISSION_DENIED"
    calls = []
    monkeypatch.setattr(api.time, "sleep", lambda seconds: calls.append(seconds))

    def operation():
        calls.append("fetch")
        if calls.count("fetch") < 2:
            raise api.Retryable("GITHUB_NETWORK_UNAVAILABLE", 3)
        return "success"

    assert api.recover(operation, still_valid=lambda: calls.append("preflight")) == "success"
    assert calls == ["preflight", "fetch", 3, "preflight", "fetch"]
    calls.clear()

    def predecessor():
        if calls:
            raise ValueError("ACTIVE_PREDECESSOR_CHANGED")

    with pytest.raises(ValueError, match="ACTIVE_PREDECESSOR_CHANGED"):
        api.recover(operation, still_valid=predecessor)
    assert calls == ["fetch", 3]


def test_shared_rate_cooldown_blocks_second_request(tmp_path, monkeypatch):
    from io import BytesIO
    from types import SimpleNamespace
    from urllib.error import HTTPError
    import release_api as api

    monkeypatch.setattr(api, "credential", lambda _: "synthetic")
    client = api.GitHub(tmp_path)
    monkeypatch.setattr(api.time, "time", lambda: 100)

    def limited(request, **_kwargs):
        raise HTTPError(request.full_url, 403, "", {"X-RateLimit-Remaining": "0",
                        "X-RateLimit-Reset": "200"}, BytesIO())

    client.opener = SimpleNamespace(open=limited)
    with pytest.raises(api.Retryable, match="GITHUB_PRIMARY_RATE_LIMIT"):
        client.fetch(api.API + "/commits/one")
    second = api.GitHub(tmp_path)
    with pytest.raises(api.Retryable, match="GITHUB_RATE_COOLDOWN"):
        second.fetch(api.API + "/commits/two")
    assert second.requests == 0
