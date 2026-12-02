"""Select existing offline checks using the files changed by a release PR."""
import argparse
import fnmatch
import os
from pathlib import Path
import subprocess


AREAS = (
    ("backend/market_data/", ("tests/test_market_quote.py", "tests/test_public_market_kline.py")),
    ("backend/services/investment_policy/", ("tests/test_investment_policy.py", "tests/test_policy*.py")),
    ("backend/services/consumption/", ("backend/services/consumption/tests",)),
    ("backend/services/action/", ("backend/services/action/tests",)),
    ("backend/services/broker_sync/", ("backend/services/broker_sync/tests", "tests/test_portfolio_sync_corrections.py")),
    ("pocs/poc03_mac_mini/", ("pocs/poc03_mac_mini/test_deployment.py",
                            "pocs/poc03_mac_mini/test_github_release.py",
                            "pocs/poc03_mac_mini/test_shared_database.py",
                            "pocs/poc03_mac_mini/test_restricted_web.py")),
)
DOC_NAMES = {"AGENTS.md", "README.md", "CHANGELOG.md", ".github/pull_request_template.md"}
RELEASE_FILES = {".github/workflows/ci.yml", "scripts/release_checks.py", "scripts/check_engineering_docs.py"}
MCP_PREFIXES = ("pocs/chatgpt_skills/", "pocs/poc02_wealth_mcp/", "pocs/poc01_private_mcp/")
WEB_CONTRACTS = (
    "pocs/poc03_mac_mini/web", "pocs/poc03_mac_mini/restricted_web", "pocs/poc03_mac_mini/policy_web",
    "backend/services/action/", "backend/api/action", "backend/api/routers/action",
)


def select(paths, full=False):
    tests = set()
    mcp = browser = frontend = False
    for path in paths:
        if path in DOC_NAMES or (path.startswith("docs/") and path.endswith(".md")):
            continue
        if path in RELEASE_FILES or path == "tests/test_release_checks.py" or path == "pocs/poc03_mac_mini/github_release.py" or path == "pocs/poc03_mac_mini/test_github_release.py":
            tests.update(("tests/test_release_checks.py", "pocs/poc03_mac_mini/test_github_release.py"))
        elif path.startswith("frontend/"):
            frontend = True
            browser |= path.startswith("frontend/tests/e2e/")
        elif path.startswith(MCP_PREFIXES):
            mcp = True
        elif path.startswith("tests/") and fnmatch.fnmatch(path, "*/test_*.py") and Path(path).is_file():
            tests.add(path)
        else:
            for prefix, targets in AREAS:
                if path.startswith(prefix):
                    tests.update(targets)
                    break
            else:
                full = True
        if path.startswith(WEB_CONTRACTS):
            browser = frontend = True
    return tests, full, mcp, frontend, browser


def git(*args):
    return subprocess.check_output(["git", *args])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--full", action="store_true")
    args = parser.parse_args()
    revision = git("rev-parse", "HEAD").decode().strip()
    if revision != args.revision:
        parser.error("checked-out commit differs from candidate")
    tree = git("rev-parse", "HEAD^{tree}").decode().strip()
    base = git("merge-base", args.base, revision).decode().strip()
    subprocess.run(["git", "diff", "--check", base, revision], check=True)
    paths = git("diff", "--name-only", "-z", "--no-renames", base, revision).decode().split("\0")[:-1]
    tests, full, mcp, frontend, browser = select(paths, args.full)
    python = any(path.endswith(".py") for path in paths)
    substantive = full or mcp or browser or bool(tests - {"tests/test_release_checks.py", "pocs/poc03_mac_mini/test_github_release.py"})
    expanded = sorted({str(p) for test in tests for p in Path().glob(test)})
    fields = {
        "revision": revision, "tree": tree, "tests": " ".join(expanded),
        "python": python, "full": full, "business": substantive, "mcp": mcp,
        "frontend": frontend, "browser": browser,
    }
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        for key, value in fields.items():
            print(f"{key}={str(value).lower() if isinstance(value, bool) else value}", file=output)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
        print(f"Commit `{revision}`, Git tree `{tree}`\n\n"
              f"Whole backend: {full}. MCP protocol: {mcp}. Frontend lint/build: {frontend}. "
              f"Browser smoke: {browser}. Selected Python tests: {', '.join(expanded) or 'none'}. "
              "Offline M5 is opt-in.", file=summary)


if __name__ == "__main__":
    main()
