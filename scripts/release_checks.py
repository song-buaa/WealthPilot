"""Select existing offline checks using the files changed by a release PR."""
import argparse
import configparser
import fnmatch
import os
import re
from pathlib import Path
import subprocess


AREAS = (
    ("backend/services/daily_wealth/", ("tests/test_daily_wealth_archive.py", "tests/test_daily_wealth_render.py", "tests/test_daily_asset_state.py")),
    ("backend/services/weekly_investment/", ("tests/test_weekly_investment.py",)),
    ("app/asset_views.py", ("tests/test_u1_asset_views.py", "tests/test_u1_api.py")),
    ("app/fx_service.py", ("tests/test_cnh_fx.py", "tests/test_u1_asset_views.py")),
    ("backend/services/asset_analysis.py", ("tests/test_u1_api.py", "tests/test_u1_asset_views.py")),
    ("backend/services/explain_policy.py", ("tests/test_v42_explain_freshness.py",)),
    ("backend/services/exit_candidates.py", ("tests/test_v42_account_candidates.py",)),
    ("backend/services/instruments/etf_holdings.py", ("tests/test_etf_refresh.py", "tests/test_policy_dynamic_etfs.py")),
    ("backend/services/instruments/etf_refresh.py", ("tests/test_etf_refresh.py",)),
    ("backend/services/investable_assets.py", ("tests/test_investable_assets.py", "tests/test_b2_allocation.py")),
    ("backend/services/portfolio_service.py", ("tests/test_u1_api.py", "tests/test_c_concentration.py")),
    ("backend/services/s3_relative_value.py", ("tests/test_s3_relative_value.py",)),
    ("backend/services/snapshot_chat.py", ("tests/test_v42_snapshot_chat.py",)),
    ("backend/services/wealth_service.py", ("tests/test_wealth_service.py", "tests/test_u1_api.py")),
    ("backend/api/allocation.py", ("tests/test_allocation_snapshot_errors.py",)),
    ("backend/api/asset_analysis.py", ("tests/test_u1_api.py",)),
    ("backend/api/broker_sync.py", ("tests/test_sync_status_projection.py", "tests/test_d1_asset_quality.py")),
    ("backend/api/decision.py", ("tests/test_v42_snapshot_chat.py",)),
    ("backend/api/discipline.py", ("tests/test_policy_integration.py", "tests/test_policy_btc_governance.py")),
    ("backend/api/portfolio.py", ("tests/test_b2_frozen_and_api.py", "tests/test_u1_api.py")),
    ("backend/api/wealth.py", ("tests/test_wealth_service.py", "tests/test_u1_api.py")),
    ("backend/market_data/", ("tests/test_market_quote.py", "tests/test_public_market_kline.py")),
    ("backend/services/market_data/", ("tests/test_market_quote.py", "tests/test_public_market_kline.py")),
    ("backend/services/investment_policy/", ("tests/test_investment_policy.py", "tests/test_policy*.py")),
    ("backend/services/position_jobs", ("tests/test_position_jobs.py", "tests/test_l1_reliability.py")),
    ("backend/services/allocation", ("tests/test_allocation_snapshot_errors.py", "tests/test_b2_allocation.py",
                                     "tests/test_b3_allocation.py", "tests/test_c_allocation_integration.py")),
    ("backend/services/consumption/", ("backend/services/consumption/tests",)),
    ("backend/api/consumption_mcp.py", ("backend/services/consumption/tests",)),
    ("backend/services/action/", ("backend/services/action/tests",)),
    ("backend/services/restricted_sync.py", ("tests/test_account_on_demand_sync.py", "tests/test_u1_asset_views.py",
                                                "tests/test_sync_status_projection.py")),
    ("backend/services/portfolio_history/", ("tests/test_b2_*.py", "tests/test_ibkr_history_sync.py")),
    ("scripts/import_trade_history.py", ("tests/test_b2_*.py",)),
    ("app/sync_status.py", ("tests/test_sync_status_projection.py",)),
    ("backend/services/broker_sync/", ("backend/services/broker_sync/tests", "tests/test_portfolio_sync_corrections.py")),
    ("docs/PATTERN_EVIDENCE_V1_REVIEW_GOVERNANCE_ACCEPTANCE.md", ("tests/technical_patterns",)),
    ("docs/pattern_review/", ("tests/technical_patterns",)),
    ("pocs/poc03_mac_mini/", ("pocs/poc03_mac_mini/test_deployment.py",
                            "pocs/poc03_mac_mini/test_github_release.py",
                            "pocs/poc03_mac_mini/test_shared_database.py",
                            "pocs/poc03_mac_mini/test_restricted_web.py",
                            "tests/test_mini_unattended_release.py")),
)
DOC_NAMES = {"AGENTS.md", "README.md", "CHANGELOG.md", "pull_request_template.md"}
RELEASE_FILES = {".github/workflows/ci.yml", "scripts/release_checks.py", "scripts/check_engineering_docs.py"}
MCP_PREFIXES = ("pocs/chatgpt_skills/", "pocs/poc02_wealth_mcp/", "pocs/poc01_private_mcp/")
MCP_BINDINGS = (
    "backend/services/portfolio_history/", "backend/services/broker_sync/account_sync.py",
    "app/asset_views.py", "app/fx_service.py", "backend/services/wealth_service.py",
    "backend/services/portfolio_service.py", "backend/services/snapshot_chat.py",
    "backend/services/exit_candidates.py",
    "backend/services/position_jobs", "backend/services/investment_policy/", "backend/services/allocation",
    "backend/services/consumption/", "backend/api/consumption_mcp.py", "app/shared_sqlite.py", "backend/mcp",
)
WEB_CONTRACTS = (
    "pocs/poc03_mac_mini/web_runner.py", "pocs/poc03_mac_mini/restricted_web", "pocs/poc03_mac_mini/policy_web",
    "backend/services/action/", "backend/api/action", "backend/api/routers/action",
    "backend/api/portfolio_governance.py", "frontend/src/components/ConfirmOrderDialog.tsx",
)


def select(paths, full=False):
    tests = set()
    mcp = browser = frontend = False
    for path in paths:
        runtime_evidence = path == "docs/PATTERN_EVIDENCE_V1_REVIEW_GOVERNANCE_ACCEPTANCE.md" or path.startswith("docs/pattern_review/")
        if Path(path).name in DOC_NAMES or (path.startswith("docs/") and path.endswith((".md", ".png", ".svg", ".jpg", ".webp")) and not runtime_evidence):
            continue
        if path in RELEASE_FILES or path in {
            "tests/test_release_checks.py", "pocs/poc03_mac_mini/github_release.py",
            "pocs/poc03_mac_mini/test_github_release.py",
        }:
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
        if path.startswith(MCP_BINDINGS):
            mcp = True
        if path.startswith(WEB_CONTRACTS) or path == "backend/restricted_web.py":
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
    expanded = {p for test in tests for p in Path().glob(test)}
    if full:
        ini = configparser.ConfigParser()
        ini.read("pytest.ini")
        full_roots = [Path(root) for root in ini.get("pytest", "testpaths").split()]
        expanded = {p for p in expanded if not any(p.is_relative_to(root) for root in full_roots)}
    expanded = sorted(map(str, expanded))
    browser_tests = sorted(path.removeprefix("frontend/") for path in paths
                           if path.startswith("frontend/tests/e2e/") and path.endswith(".spec.ts") and Path(path).is_file())
    if any(re.fullmatch(r"[a-zA-Z0-9_./-]+", path) is None for path in expanded + browser_tests):
        parser.error("unsupported test path")
    mcp_tests = set()
    if mcp:
        if any(path.startswith("pocs/poc01_private_mcp/") for path in paths):
            mcp_tests.add("pocs/poc01_private_mcp/tests/test_http.py")
        if any(path.startswith("pocs/poc02_wealth_mcp/") for path in paths):
            mcp_tests.add("pocs/poc02_wealth_mcp/test_http.py")
        if any(path.startswith(("pocs/chatgpt_skills/",) + MCP_BINDINGS) for path in paths):
            mcp_tests.add("pocs/chatgpt_skills")
    fields = {
        "revision": revision, "tree": tree, "tests": " ".join(expanded),
        "python": python, "full": full, "business": substantive, "mcp": mcp,
        "frontend": frontend, "browser": browser,
        "mcp_tests": " ".join(sorted(mcp_tests)), "browser_tests": " ".join(browser_tests),
        "native_sync": any("guojin_native" in path or "/guojin/" in path for path in paths),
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
