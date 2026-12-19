import importlib.util
from pathlib import Path
import subprocess

import pytest


spec = importlib.util.spec_from_file_location(
    "mini_unattended_release",
    Path(__file__).resolve().parents[1] / "pocs/poc03_mac_mini/unattended_release.py",
)
mini = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mini)


def test_only_exact_operation_and_full_hash_accepted():
    sha = "2" * 40
    assert mini.request(f"apply {sha}", {"apply"}) == ("apply", sha)
    assert mini.request("probe", {"probe", "apply"}) == ("probe", None)
    for command in ("sh", f"apply {sha};id", f"apply {sha} /bin/sh", "apply main", "probe  ",
                    f"stage {sha}", "apply " + "F" * 40):
        with pytest.raises(ValueError):
            mini.request(command, {"probe", "apply"})


def test_github_fetch_rejects_alternate_host_and_repo(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(mini.__file__).parent))
    import release_api

    monkeypatch.setattr(release_api, "credential", lambda _: "synthetic")
    client = release_api.GitHub(Path("/unused"))
    monkeypatch.setattr(client.opener, "open", lambda *_args, **_kwargs: pytest.fail("unexpected request"))
    for url in ("http://api.github.com/repos/song-buaa/WealthPilot/commits/x",
                "https://api.github.com.evil.test/repos/song-buaa/WealthPilot/commits/x",
                "https://api.github.com/repos/other/WealthPilot/commits/x"):
        with pytest.raises(ValueError, match="GITHUB_ENDPOINT_REFUSED"):
            client.fetch(url)


def test_user_commands_drop_privileges_before_python(monkeypatch):
    submitted = []

    def capture(*args, **kwargs):
        submitted.extend(args)
        return subprocess.CompletedProcess(args, 0, "OK", "")

    monkeypatch.setattr(mini, "run", capture)
    assert mini.user_run("local-health") == "OK"
    assert submitted[:7] == ["/usr/bin/sudo", "-n", "-H", "-u", "songbin", "--", "/usr/bin/env"]
    assert submitted[7] == "-i"
    assert submitted[-4:] == [mini.SERVICE_PYTHON, "-IB", str(mini.TOOL / "unattended_release.py"), "local-health"]


def test_protected_pin_refuses_symlink(tmp_path):
    source = tmp_path / "source"
    source.write_text("data")
    link = tmp_path / "link"
    link.symlink_to(source)
    with pytest.raises(ValueError, match="UNTRUSTED_PIN"):
        mini.bytes_for(link, source.stat().st_uid)


@pytest.mark.parametrize("worker", ["", " /jobs/analysis-prepare", " /jobs/run_broker_sync"])
def test_idle_mcp_listener_is_not_a_prepare_job(monkeypatch, worker):
    def capture(*args, **kwargs):
        if args[0] == "/bin/launchctl":
            output = "\tactive count = 0\n\tstate = not running"
        else:
            output = (f"/usr/bin/python3 {mini.ROOT}/current/code/server.py"
                      f" --prepare-config {mini.ROOT}/config/analysis-prepare.json{worker}")
        return subprocess.CompletedProcess(args, 0, output, "")

    monkeypatch.setattr(mini, "run", capture)
    if worker:
        with pytest.raises(ValueError, match="ACTIVE_WORK_OR_MAINTENANCE"):
            mini.ensure_idle()
    else:
        mini.ensure_idle()


def test_shared_migration_preserves_old_inventory(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(mini.__file__).parent))
    from shared_release import BOOTSTRAP, validate_plan

    old = {"portfolios": {"rows": 1, "digest": "unchanged"}}
    plan = {
        "schema": "wealthpilot.manual_wealth-migration.v1",
        "old_schema_sha256": BOOTSTRAP["before_schema"],
        "target_schema_sha256": BOOTSTRAP["after_schema"],
        "portfolio_id": 1,
        "corrections": [],
        "ddl": ["CREATE TABLE manual_wealth_receipts (portfolio_id INTEGER)"],
        "before_inventory": old,
        "target_inventory": {**old, "manual_wealth_receipts": {"rows": 0}},
    }
    validate_plan(mini.require, plan, BOOTSTRAP)
    for key, value, error in [
        ("ddl", ["DROP TABLE portfolios"], "ADDITIVE_TABLE"),
        ("corrections", [{"position": 1}], "BINDING_MISMATCH"),
        ("target_inventory", {**old, "manual_wealth_receipts": {"rows": 1}}, "NEW_TABLE_NOT_EMPTY"),
        ("target_inventory", {"manual_wealth_receipts": {"rows": 0}}, "OLD_INVENTORY_CHANGED"),
    ]:
        with pytest.raises(ValueError, match=error):
            validate_plan(mini.require, {**plan, key: value}, BOOTSTRAP)


def test_shared_release_stays_stopped_after_ddl_failure(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(mini.__file__).parent))
    import shared_release

    old, target = "1" * 40, "2" * 40
    steps = []

    class Migration:
        bridge_installed = False
        ddl_started = False
        receipt = tmp_path / "receipt"

        def __init__(self, *_args, **_kwargs):
            pass

        def preflight(self):
            steps.append("preflight")

        def apply(self):
            self.ddl_started = True
            raise ValueError("INTERRUPTED_DDL")

    from contextlib import nullcontext

    monkeypatch.setattr(shared_release, "SharedRelease", Migration)
    monkeypatch.setattr(mini, "TOOL", tmp_path)
    monkeypatch.setattr(mini, "locked", nullcontext)
    monkeypatch.setattr(mini, "live_locks", nullcontext)
    monkeypatch.setattr(mini, "current", lambda: old)
    monkeypatch.setattr(mini, "trusted", lambda _path: None)
    from types import SimpleNamespace
    monkeypatch.setattr(mini, "github_client", lambda: SimpleNamespace(fetch=None))
    monkeypatch.setattr(mini, "verify_github", lambda *_: {"tree": "3" * 40})
    monkeypatch.setattr(shared_release, "manifest", lambda *_: {})
    monkeypatch.setattr(shared_release, "check_window", lambda *_: None)
    monkeypatch.setattr(mini, "user_run", lambda action, *_args: steps.append(action))
    monkeypatch.setattr(mini, "ensure_idle", lambda: None)
    monkeypatch.setattr(mini, "apply_plists", lambda *_args: ({}, {}))
    monkeypatch.setattr(mini, "stop", lambda: steps.append("stop"))
    monkeypatch.setattr(mini, "start_missing", lambda: pytest.fail("writers must stay stopped"))
    monkeypatch.setitem(mini.sys.modules, mini.__name__, mini)

    with pytest.raises(ValueError, match="SHARED_RELEASE_STOPPED_FOR_RECOVERY"):
        mini.cutover(target, with_migration=True)
    assert steps == ["preflight", "local-preflight", "local-backup", "stop", "stop", "local-restore"]
    with pytest.raises(ValueError, match="SHARED_RELEASE_PENDING_OPERATOR_RECOVERY"):
        mini.cutover("4" * 40)


def test_shared_release_copies_contract_with_service_python(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace

    monkeypatch.syspath_prepend(str(Path(mini.__file__).parent))
    from shared_release import SharedRelease

    migration = SharedRelease.__new__(SharedRelease)
    migration.directory = tmp_path / "diagnostics"
    migration.directory.mkdir()  # An empty directory may survive a pre-DDL failure.
    migration.contract = tmp_path / "contract.json"
    migration.contract.write_bytes(b"private fixture")
    migration.release = tmp_path
    migration.deploy = SimpleNamespace(DBS=())
    migration.verify_closed = lambda: None

    def owner(*args):
        subprocess.run([sys.executable, *args], check=True, capture_output=True, text=True)

    def migrate(*args):
        assert args[0] == "plan"
        assert (migration.directory / "database-contract.before.json").read_bytes() == b"private fixture"
        raise ValueError("STOP_BEFORE_SYNTHETIC_DDL")

    migration.owner = owner
    migration.migrate = migrate
    with pytest.raises(ValueError, match="STOP_BEFORE_SYNTHETIC_DDL"):
        migration.apply()


def test_verify_github_reuses_tree_from_live_ancestry(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(mini.__file__).parent))
    import github_release

    revision, tree = "a" * 40, "b" * 40
    calls = []

    def fetch(url):
        calls.append(url)
        return {"status": "ahead", "merge_base_commit": {"sha": revision, "commit": {"tree": {"sha": tree}}}}

    def evidence(sha, observed_tree, *, fetch):
        assert sha == revision and observed_tree == tree
        return {"revision": sha, "tree": observed_tree}

    monkeypatch.setattr(github_release, "release_validation_evidence", evidence)
    assert mini.verify_github(revision, fetch)["tree"] == tree
    assert len(calls) == 1 and "/compare/" in calls[0]
    assert mini.verify_github(revision, fetch, staged_tree=tree)["tree"] == tree
    assert len(calls) == 1
    with pytest.raises(ValueError, match="RELEASE_NOT_MAIN_ANCESTOR"):
        mini.verify_github("c" * 40, fetch)


GUOJIN = "com.wealthpilot.guojin-native-twice-daily"
ABSENT = f'Bad request.\nCould not find service "{GUOJIN}" in domain for user gui: 501\n'
DISABLED = f'\t"{GUOJIN}" => disabled\n'


@pytest.mark.parametrize(("status", "stdout", "stderr", "disabled_status", "override", "expected"), [
    (0, "\tactive count = 0\n\tstate = not running\n", "", 0, "", "IDLE"),
    (0, "\tactive count = 1\n\tstate = running\n\t\tactive count = 0\n\t\tstate = not running\n",
     "", 0, DISABLED, "GUOJIN_ACTIVE"),
    (113, "", ABSENT, 0, DISABLED, "RETIRED"),
    (113, "", ABSENT, 0, DISABLED.replace("disabled", "enabled"), "GUOJIN_STATE_UNKNOWN"),
    (113, "", ABSENT, 0, DISABLED.replace(GUOJIN, GUOJIN + ".other"), "GUOJIN_STATE_UNKNOWN"),
    (113, "", ABSENT, 0, DISABLED + DISABLED.replace("disabled", "enabled"), "GUOJIN_STATE_UNKNOWN"),
    (113, "", ABSENT, 1, DISABLED, "GUOJIN_STATE_UNKNOWN"),
    (1, "", "Operation not permitted", 0, DISABLED, "GUOJIN_STATE_UNKNOWN"),
    (113, "", ABSENT.replace("501", "502"), 0, DISABLED, "GUOJIN_STATE_UNKNOWN"),
])
def test_guojin_release_state(monkeypatch, status, stdout, stderr, disabled_status, override, expected):
    def run(*args, check=True):
        assert not check
        assert args[0] == "/bin/launchctl"
        if args[1] == "print":
            assert args[2] == f"gui/501/{GUOJIN}"
            return subprocess.CompletedProcess(args, status, stdout, stderr)
        assert args[1:] == ("print-disabled", "gui/501")
        assert status == 113 and stderr == ABSENT
        return subprocess.CompletedProcess(args, disabled_status, override, "")

    monkeypatch.setattr(mini, "run", run)
    if expected in {"IDLE", "RETIRED"}:
        assert mini.guojin_release_state() == expected
    else:
        with pytest.raises(ValueError, match=expected):
            mini.guojin_release_state()


def test_retired_guojin_with_surviving_sync_process_still_blocks_release(monkeypatch):
    monkeypatch.setattr(mini, "guojin_release_state", lambda: "RETIRED")
    monkeypatch.setattr(mini, "run", lambda *args: subprocess.CompletedProcess(
        args, 0, f"python {mini.ROOT}/current/code/backend/scripts/guojin_daily_sync.py\n", ""))
    with pytest.raises(ValueError, match="ACTIVE_WORK_OR_MAINTENANCE"):
        mini.ensure_idle()
