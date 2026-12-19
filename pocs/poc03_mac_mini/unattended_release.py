"""On the Mini, install this module and its existing verifier in a root-owned directory.

The SSH dispatcher may prepare as the service user. Only the fixed apply/probe
entry is admitted by sudoers. Never import modules from a release as root.
"""
from contextlib import ExitStack, closing, contextmanager
import fcntl
import json
import os
from pathlib import Path
import plistlib
import pwd
import re
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from urllib.request import ProxyHandler, build_opener

HOME = Path("/Users/songbin")
USER = "songbin"
ROOT = HOME / "Library/Application Support/WealthPilotProd"
TOOL = Path("/private/etc/wealthpilot/unattended")
ENTRY = TOOL / "root"
HOST = "Mac-mini.local"
SERVICE_PYTHON = "/opt/homebrew/bin/python3.11"
LABELS = ("full-backend", "full-web", "restricted-web", "readonly-mcp", "secure-tunnel")
USER_PINS = (
    ROOT / "config/runtime.json", ROOT / "config/web.json",
    ROOT / "full-app/Run_Full_Backend.py", ROOT / "full-app/Run_Full_React.mjs",
    ROOT / "skills-iteration1/Run_Skills_Endpoint.py",
)
TRUST = Path("/private/etc/wealthpilot/policy-fast-release.json")
BACKEND_LOG = TOOL / "backend.log"
BACKEND_PLIST = Path("/Library/LaunchDaemons/com.wealthpilot.full-backend.plist")
WEB_PLIST = Path("/Library/LaunchDaemons/com.wealthpilot.restricted-web.plist")
ENV = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": "/var/root", "LANG": "C",
       "GIT_TERMINAL_PROMPT": "0", "PIP_NO_INPUT": "1", "PYTHON_DOTENV_DISABLED": "1"}
SHA = re.compile(r"[0-9a-f]{40}")
DBS = (ROOT / "data/wealthpilot.db", ROOT / "data/e1/research.db")
LIVE_LOCKS = (
    ROOT.parent / "MacMiniStorageMaintenance/wealthpilot-capacity.lock",
    ROOT / "guojin-native/inbox/automation.lock",
    ROOT / "data/private-analysis-results/active.lock",
    ROOT / "data/consumption-gmail/gmail-sync.lock",
)


def require(ok, message):
    if not ok:
        raise ValueError(message)


def request(raw, permitted):
    fields = raw.split(" ")
    action = fields[0]
    require(action in permitted, "COMMAND_NOT_ALLOWED")
    count = 1 if action in {"probe", "status"} else 2
    require(len(fields) == count and (count == 1 or SHA.fullmatch(fields[1])), "INVALID_COMMAND")
    return action, fields[1] if count == 2 else None


def run(*args, timeout=20, check=True, env=None):
    return subprocess.run(args, env=ENV if env is None else env, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=timeout, check=check)


def trusted(path):
    for entry in (path, *path.parents):
        info = entry.lstat()
        require(info.st_uid == 0 and not info.st_mode & 0o022 and not entry.is_symlink(),
                "UNTRUSTED_PRIVILEGED_PATH")


def github_client():
    trusted(TOOL / "release_api.py")
    from release_api import GitHub
    return GitHub(TOOL)


def verify_github(revision, fetch, *, staged_tree=None):
    from github_release import release_validation_evidence
    from release_api import API

    tree = staged_tree
    if tree is None:
        comparison = fetch(f"{API}/compare/{revision}...main?per_page=1")
        base = comparison["merge_base_commit"]
        require(comparison["status"] in {"ahead", "identical"} and
                base["sha"] == revision, "RELEASE_NOT_MAIN_ANCESTOR")
        # Reuse the SHA-bound tree returned in the live ancestry response.
        tree = base["commit"]["tree"]["sha"]
    return release_validation_evidence(revision, tree, fetch=fetch)


def root_call(action, *args, intent=None):
    return subprocess.run(("/usr/bin/sudo", "-kn", str(ENTRY), action, *args), env=ENV,
                          input=intent or "", capture_output=True, text=True, check=True,
                          timeout=5500).stdout.strip()


def stage_evidence(revision, tree):
    return json.loads(root_call("probe", intent=f"stage {revision} {tree}\n"))


def probe(intent):
    from release_api import recover

    if intent:
        match = re.fullmatch(r"stage ([0-9a-f]{40}) ([0-9a-f]{40})\n", intent)
        require(match, "INVALID_PROBE_INTENT")
        revision, tree = match.groups()
        client = github_client()
        proof = recover(lambda: verify_github(revision, client.fetch, staged_tree=tree))
        print(json.dumps(proof))
        return
    client = github_client()
    old = current()

    def check_predecessor():
        require(current() == old, "ACTIVE_PREDECESSOR_CHANGED")

    recover(lambda: verify_github(old, client.fetch), still_valid=check_predecessor)
    with locked():
        check_predecessor()
        apply_plists(old, old)
    print("ROOT_PROBE_PASS")
    print(json.dumps({"github_auth": "fine_grained_pat", "requests": client.requests,
                      "revalidated": client.revalidated, "quota": client.quota}))


def bytes_for(path, owner):
    require(not path.is_symlink() and stat.S_ISREG(path.lstat().st_mode) and
            path.stat().st_uid == owner and not path.stat().st_mode & 0o022, "UNTRUSTED_PIN")
    return path.read_bytes()


def atomic(path, data):
    info = path.stat()
    fd, name = tempfile.mkstemp(prefix=".wp-release-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            os.fchmod(out.fileno(), stat.S_IMODE(info.st_mode))
            if os.geteuid() == 0:
                os.fchown(out.fileno(), info.st_uid, info.st_gid)
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def current():
    release = Path(os.readlink(ROOT / "current"))
    require(release.parent == ROOT / "releases" and SHA.fullmatch(release.name),
            "CURRENT_RELEASE_BINDING_INVALID")
    return release.name


def apply_plists(old, new):
    originals, updates = {}, {}
    for name in LABELS:
        path = Path("/Library/LaunchDaemons") / f"com.wealthpilot.{name}.plist"
        trusted(path)
        raw = bytes_for(path, 0)
        plist = plistlib.loads(raw)
        require(plist.get("Label") == f"com.wealthpilot.{name}", "LAUNCHD_LABEL_MISMATCH")
        args = plist.get("ProgramArguments", [])
        if path == BACKEND_PLIST:
            require(args[:9] == ["/bin/launchctl", "asuser", "501", "/usr/bin/sudo", "-n",
                                 "-H", "-u", USER, "--"] and len(args) == 11 and
                    args[-1] == str(USER_PINS[2]) and "Program" not in plist and
                    plist.get("WorkingDirectory") == str(ROOT / "releases" / old / "code"),
                    "BACKEND_PRIVILEGE_DROP_OR_PIN_MISMATCH")
            # launchd opens these before the existing sudo privilege drop. Use
            # a regular file that the service UID cannot replace with a symlink.
            log_file = BACKEND_LOG.lstat()
            require(stat.S_ISREG(log_file.st_mode) and log_file.st_uid == pwd.getpwnam(USER).pw_uid
                    and not log_file.st_mode & 0o077, "UNTRUSTED_BACKEND_LOG")
            for key in ("StandardOutPath", "StandardErrorPath"):
                plist[key] = str(BACKEND_LOG)
            raw = plistlib.dumps(plist)
            plist["WorkingDirectory"] = str(ROOT / "releases" / new / "code")
        else:
            require(plist.get("UserName") == USER, "SERVICE_USER_MISMATCH")
        if path == WEB_PLIST:
            prefix = str(ROOT / "releases" / old)
            require(args[:2] == [prefix + "/envs/web/bin/python",
                                 prefix + "/code/pocs/poc03_mac_mini/web_runner.py"],
                    "RESTRICTED_WEB_PIN_MISMATCH")
            plist["ProgramArguments"] = [arg.replace(prefix, str(ROOT / "releases" / new), 1)
                                         if i < 2 else arg for i, arg in enumerate(args)]
        if path in {BACKEND_PLIST, WEB_PLIST}:
            originals[path], updates[path] = raw, plistlib.dumps(plist)
    trusted(TRUST)
    raw = bytes_for(TRUST, 0)
    trust = json.loads(raw)
    require(trust.get("code_sha") == old and set(trust.get("probes", {})) == {"ACTIVE", "CANDIDATE"},
            "POLICY_TRUST_PIN_MISMATCH")
    for roles in trust["probes"].values():
        require(len(roles) == 6, "POLICY_TRUST_PROBE_COUNT")
        for args in roles.values():
            require([idx for idx, value in enumerate(args) if old in value] == [6],
                    "POLICY_TRUST_PROBE_MISMATCH")
            args[6] = args[6].replace(old, new, 1)
    trust["code_sha"] = new
    originals[TRUST], updates[TRUST] = raw, json.dumps(trust, indent=2).encode() + b"\n"
    return originals, updates


def user_run(*args, timeout=60):
    return run("/usr/bin/sudo", "-n", "-H", "-u", USER, "--", "/usr/bin/env", "-i",
               f"HOME={HOME}", "PATH=/usr/bin:/bin:/usr/sbin:/sbin", "GIT_TERMINAL_PROMPT=0",
               # The unprivileged preflight reads the live WAL using the service SQLite runtime.
               SERVICE_PYTHON, "-IB", str(TOOL / "unattended_release.py"), *args,
               timeout=timeout).stdout


def stage(revision):
    from github_release import install_github
    from web_deploy import build_web, verify_dist

    os.environ.update(GIT_TERMINAL_PROMPT="0", PIP_NO_INPUT="1", PYTHON_DOTENV_DISABLED="1")
    release = ROOT / "releases" / revision
    if not release.exists():
        install_github(ROOT, revision, SERVICE_PYTHON, evidence_reader=stage_evidence)
    if not (release / "web-dist").is_dir():
        build_web(release)
    verify_dist(release)
    print("INACTIVE_RELEASE_READY")


def preflight_local(old, new, tree):
    from common import check_revision
    from web_deploy import verify_dist

    release = ROOT / "releases" / new
    require(current() == old, "ACTIVE_PREDECESSOR_CHANGED")
    check_revision(release / "code", new)
    got = run("/usr/bin/git", "-C", str(release / "code"), "rev-parse", "HEAD^{tree}",
              env=dict(ENV, HOME=str(HOME))).stdout.strip()
    require(got == tree, "INSTALLED_TREE_MISMATCH")
    run("/usr/bin/git", "-C", str(release / "code"), "merge-base", "--is-ancestor", old, new,
        env=dict(ENV, HOME=str(HOME)))
    verify_dist(release)
    require((release / "code/frontend/node_modules/vite/dist/node/index.js").is_file() and
            (release / "code/frontend/dist/index.html").read_bytes() ==
            (release / "web-dist/index.html").read_bytes(), "FULL_WEB_ARTIFACT_MISMATCH")
    with closing(sqlite3.connect(DBS[0].as_uri() + "?mode=ro", uri=True, timeout=4)) as db:
        require({r[0] for r in db.execute("SELECT DISTINCT status FROM order_records")}
                <= {"filled", "cancelled", "rejected"}, "ACTIVE_ORDER_REQUIRES_COORDINATION")
        require(db.execute("SELECT 1 FROM position_snapshot_runs WHERE status='running' "
                           "AND (portfolio_id IS NOT NULL OR started_at >= datetime('now','-1 day')) "
                           "LIMIT 1").fetchone() is None, "ACTIVE_BROKER_SYNC")
    for path in USER_PINS:
        raw = bytes_for(path, os.getuid())
        require(old.encode() in raw and new.encode() not in raw, "USER_PIN_MISMATCH")


def user_change(action, old, new):
    # This routine runs only as the service user, even when invoked by root.
    saved = ROOT / "run" / f"release-pin-backup-{new}"
    if action == "backup":
        require(current() == old, "ACTIVE_PREDECESSOR_CHANGED")
        saved.mkdir(mode=0o700)
        for path in USER_PINS:
            (saved / path.name).write_bytes(bytes_for(path, os.getuid()))
        return
    for path in USER_PINS:
        raw = bytes_for(saved / path.name, os.getuid())
        if action == "switch":
            require(path.read_bytes() == raw and old.encode() in raw, "USER_PIN_CHANGED")
            raw = raw.replace(old.encode(), new.encode())
        atomic(path, raw)
    target = new if action == "switch" else old
    with tempfile.TemporaryDirectory(prefix=".wp-release-", dir=ROOT) as directory:
        link = Path(directory) / "current"
        link.symlink_to(ROOT / "releases" / target)
        os.replace(link, ROOT / "current")


def job(name, operation, check=True):
    key = f"com.wealthpilot.{name}"
    if operation == "bootstrap":
        return run("/bin/launchctl", operation, "system", f"/Library/LaunchDaemons/{key}.plist")
    return run("/bin/launchctl", operation, f"system/{key}", check=check)


def stop():
    for name in reversed(LABELS):
        job(name, "bootout", check=False)
    for _ in range(45):
        if all(job(name, "print", check=False).returncode != 0 for name in LABELS) and not any(
                run("/usr/sbin/lsof", "-t", str(db), check=False).stdout.strip() for db in DBS):
            return
        time.sleep(1)
    raise ValueError("LAUNCHD_UNLOAD_TIMEOUT")


def healthy(revision):
    opener = build_opener(ProxyHandler({}))
    for _ in range(60):
        try:
            if all("state = running" in job(name, "print").stdout for name in LABELS):
                for endpoint in ("8790/api/health", "8791/api/web/status", "18790/api/health"):
                    with opener.open("http://127.0.0.1:" + endpoint, timeout=2) as handle:
                        require(handle.status == 200, "HTTP_HEALTH_FAILED")
                        if endpoint.startswith("8791/"):
                            require(json.load(handle)["revision"] == revision, "WEB_REVISION_MISMATCH")
                # MCP initialize runs as the unprivileged service user.
                user_run("local-health", timeout=12)
                return
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            pass
        time.sleep(1)
    raise ValueError("PRODUCTION_HEALTH_TIMEOUT")


def guojin_release_state():
    domain = "gui/501"
    label = "com.wealthpilot.guojin-native-twice-daily"
    service = run("/bin/launchctl", "print", f"{domain}/{label}", check=False)
    if service.returncode == 0:
        # Only the first-level job fields count. Nested launchd service
        # fields describe dependencies and need not themselves be idle.
        fields = [line[1:] for line in service.stdout.splitlines()
                  if line.startswith(("\tactive count = ", "\tstate = "))]
        require(sorted(fields) == ["active count = 0", "state = not running"], "GUOJIN_ACTIVE")
        return "IDLE"

    absent = f'Could not find service "{label}" in domain for user gui: 501'
    require(service.returncode == 113 and absent in
            {line.strip() for line in (service.stdout + "\n" + service.stderr).splitlines()},
            "GUOJIN_STATE_UNKNOWN")
    disabled = run("/bin/launchctl", "print-disabled", domain, check=False)
    # Always require an explicit override for the exact job. A vanished
    # job, disabled parent, wrong domain, or launchctl failure is not proof.
    expected = re.escape(f'"{label}"') + r"\s*=>\s*disabled\s*,?"
    matches = [line.strip() for line in disabled.stdout.splitlines()
               if line.strip().startswith(f'"{label}"')]
    require(disabled.returncode == 0 and len(matches) == 1 and
            re.fullmatch(expected, matches[0]), "GUOJIN_STATE_UNKNOWN")
    return "RETIRED"


def ensure_idle():
    guojin_release_state()
    login = run("/bin/ps", "-axo", "command=").stdout.splitlines()
    # The standing MCP listener advertises this configuration even when idle.
    # Strip only that argument; continue matching worker markers on the same line.
    prepare_config = re.escape(f" --prepare-config {ROOT / 'config/analysis-prepare.json'}")
    commands = (re.sub(prepare_config + r"(?=\s|$)", "", row) for row in login)
    require(not any(str(ROOT) in row and re.search(
        r"analysis-prepare|refresh_etf_evidence\.py(?!.*--watch)|"
        r"execute_once|run_broker_sync|run_consumption_sync|guojin_daily_sync\.py|"
        r"position-analysis|company-pool-", row)
        for row in commands), "ACTIVE_WORK_OR_MAINTENANCE")


@contextmanager
def locked():
    with (TOOL / "cutover.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


@contextmanager
def live_locks():
    with ExitStack() as stack:
        for path in LIVE_LOCKS:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            stack.callback(os.close, fd)
            require(stat.S_ISREG(os.fstat(fd).st_mode), "UNSAFE_EXISTING_LOCK")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def start_missing():
    for name in LABELS:
        if job(name, "print", check=False).returncode != 0:
            job(name, "bootstrap")


def cutover(revision, *, with_migration=False):
    from release_api import recover

    trusted(TOOL / "shared_release.py")
    from shared_release import BOOTSTRAP_TARGET, SharedRelease, check_window, manifest

    old = current()
    pending = TOOL / "shared-release.pending"
    saved = TOOL / ("rollback-" + revision)
    require(not pending.exists(), "SHARED_RELEASE_PENDING_OPERATOR_RECOVERY")
    if with_migration and old == revision and (saved / "result.json").is_file():
        with locked(), live_locks():
            require(current() == old and not pending.exists(), "ACTIVE_PREDECESSOR_CHANGED")
            trusted(saved / "result.json")
            result = json.loads((saved / "result.json").read_text())
            require(result.get("revision") == revision and result.get("migration"), "MIGRATION_RECEIPT_REQUIRED")
            healthy(revision)
            print(json.dumps({**result, "replayed": True}))
            return
    require(old != revision, "RELEASE_ALREADY_ACTIVE")
    require(with_migration or revision != BOOTSTRAP_TARGET, "EXPLICIT_SHARED_RELEASE_REQUIRED")

    def check_predecessor():
        require(current() == old, "ACTIVE_PREDECESSOR_CHANGED")
        require(not pending.exists(), "SHARED_RELEASE_PENDING_OPERATOR_RECOVERY")
        if with_migration:
            check_window(require)

    client = github_client()

    def read_evidence():
        proof = verify_github(revision, client.fetch)
        profile = manifest(sys.modules[__name__], revision, proof["tree"], client.fetch) if with_migration else None
        return proof, profile

    proof, profile = recover(read_evidence, still_valid=check_predecessor)
    with locked(), live_locks():
        check_predecessor()
        migration = SharedRelease(sys.modules[__name__], revision, proof, old, profile=profile) if with_migration else None
        if migration:
            migration.preflight()
        user_run("local-preflight", old, revision, proof["tree"])
        ensure_idle()
        originals, updates = apply_plists(old, revision)
        fingerprints = {path: bytes_for(path, 0) for path in originals}
        release_receipt = {"previous": old, "evidence": proof}
        if migration and saved.is_dir():
            # The previous pre-DDL rollback kept these exact backups. Every
            # launch pin is checked again during local-switch.
            trusted(saved / "receipt.json")
            require(not (saved / "result.json").exists()
                    and json.loads((saved / "receipt.json").read_text()) == release_receipt,
                    "PREVIOUS_ATTEMPT_RECONCILIATION_REQUIRED")
            for path, raw in originals.items():
                require(bytes_for(saved / path.name, 0) == raw, "PREVIOUS_ATTEMPT_PRIVILEGED_PIN_MISMATCH")
        else:
            user_run("local-backup", old, revision)
            saved.mkdir(mode=0o700)
            for path, raw in originals.items():
                (saved / path.name).write_bytes(raw)
            (saved / "receipt.json").write_text(json.dumps(release_receipt))
        try:
            stop()
        except Exception:
            try:
                if job("full-backend", "print", check=False).returncode != 0:
                    atomic(BACKEND_PLIST, originals[BACKEND_PLIST])
                start_missing()
                healthy(old)
            except Exception as exc:
                raise ValueError("UNLOAD_RECOVERY_NEEDS_OPERATOR") from exc
            raise ValueError("UNLOAD_FAILED_PREVIOUS_RELEASE_HEALTHY")
        try:
            if migration:
                # Write the marker before the first possible database change.
                with pending.open("x") as journal:
                    journal.write(json.dumps({"revision": revision, "previous": old, "tree": proof["tree"],
                                              "receipt": str(migration.receipt)}))
                    journal.flush()
                    os.fsync(journal.fileno())
                migration.apply()
            user_run("local-switch", old, revision)
            if migration:
                migration.bridge("install")
            for path, raw in updates.items():
                require(bytes_for(path, 0) == fingerprints[path], "PRIVILEGED_PIN_CHANGED")
                atomic(path, raw)
            if migration:
                migration.allow_writers()
            start_missing()
            healthy(revision)
            require(current() == revision, "ACTIVE_RELEASE_MISMATCH")
        except Exception:
            try:
                stop()
                user_run("local-restore", old, revision)
                if migration and migration.bridge_installed:
                    migration.bridge("rollback")
                for path, raw in originals.items():
                    atomic(path, raw)
                if not migration or not migration.ddl_started:
                    start_missing()
                    healthy(old)
                    if migration:
                        pending.unlink(missing_ok=True)
            except Exception as exc:
                raise ValueError("CUTOVER_ROLLBACK_NEEDS_OPERATOR") from exc
            if migration and migration.ddl_started:
                raise ValueError("SHARED_RELEASE_STOPPED_FOR_RECOVERY")
            raise ValueError("CUTOVER_FAILED_ROLLED_BACK")
        result = {"status": "PASS", **proof, "previous": old,
                  "github_requests": client.requests, "github_quota": client.quota,
                  "github_revalidated": client.revalidated}
        if migration:
            result["migration"] = migration.summary()
        (saved / "result.json").write_text(json.dumps(result))
        if migration:
            pending.unlink()
        print(json.dumps(result))


def local_health():
    # Official endpoint readiness: a body/handshake problem is a health failure.
    opener = build_opener(ProxyHandler({}))
    payload = json.dumps({"jsonrpc":"2.0","id":1,"method":"initialize","params":{
        "protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"release-health","version":"1"}}}).encode()
    from urllib.request import Request
    call = Request("http://127.0.0.1:8788/mcp", data=payload,
                   headers={"Content-Type":"application/json","Accept":"application/json, text/event-stream"})
    with opener.open(call, timeout=3) as response:
        stream = "text/event-stream" in response.headers.get("Content-Type", "")
        if stream:
            for line in response:
                if line.startswith(b"data:"):
                    result = json.loads(line[5:])
                    break
            else:
                raise ValueError("MCP_INITIALIZE_EMPTY")
        else:
            result = json.load(response)
        require("serverInfo" in result.get("result", {}), "MCP_INITIALIZE_FAILED")


def main():
    os.umask(0o077)
    trusted(TOOL / "unattended_release.py")
    sys.path.insert(0, str(TOOL))
    require(socket.gethostname() == HOST, "HOSTNAME_CONFIRMATION_MISMATCH")
    if os.geteuid() == 0:
        action, revision = request(" ".join(sys.argv[1:]), {"probe", "apply", "migrate"})
        if action == "probe":
            probe(sys.stdin.read(89) if not sys.stdin.isatty() else "")
        else:
            cutover(revision, with_migration=action == "migrate")
        return
    require(os.getuid() == pwd.getpwnam(USER).pw_uid, "DEPLOY_SERVICE_USER_REQUIRED")
    if sys.argv[1:] == ["ssh"]:
        action, revision = request(os.environ.get("SSH_ORIGINAL_COMMAND", ""), {"probe", "status", "stage", "apply", "migrate"})
        if action == "status":
            print("ACTIVE_REVISION=" + current())
        elif action == "stage":
            require(sys.version_info[:2] == (3, 11), "SERVICE_PYTHON_REQUIRED")
            stage(revision)
        else:
            args = (revision,) if revision else ()
            # Ignore existing timestamps and never allow a password prompt.
            print(root_call(action, *args))
        return
    command, *args = sys.argv[1:]
    if command == "local-preflight":
        preflight_local(*args)
    elif command == "local-health":
        local_health()
    elif command in {"local-backup", "local-switch", "local-restore"}:
        user_change(command.split("-", 1)[1], *args)
    else:
        raise ValueError("COMMAND_NOT_ALLOWED")


if __name__ == "__main__":
    try:
        main()
    except Exception as err:
        if isinstance(err, subprocess.CalledProcessError):
            public = [line for line in err.stderr.splitlines() if re.fullmatch(r"[A-Z_]+", line)]
            print(public[-1] if public else "DEPLOY_SUBPROCESS_FAILED", file=sys.stderr)
        else:
            message = str(err)
            print(message if re.fullmatch(r"[A-Z_]+", message) else type(err).__name__, file=sys.stderr)
        raise SystemExit(1)
