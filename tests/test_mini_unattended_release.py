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
    def must_not_run(*args, **kwargs):
        pytest.fail("unexpected subprocess")

    monkeypatch.setattr(mini, "run", must_not_run)
    for url in ("http://api.github.com/repos/song-buaa/WealthPilot/commits/x",
                "https://api.github.com.evil.test/repos/song-buaa/WealthPilot/commits/x",
                "https://api.github.com/repos/other/WealthPilot/commits/x"):
        with pytest.raises(ValueError, match="GITHUB_ENDPOINT_REFUSED"):
            mini.fetch(url)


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
            output = "active count = 0\nstate = not running"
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
