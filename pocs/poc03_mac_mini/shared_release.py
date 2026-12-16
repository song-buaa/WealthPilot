"""Restricted shared SQLite cutover profile, reusing B0 and the installed deployer."""

import base64
import datetime as dt
import json
from pathlib import Path
import re
import shutil

# Compatibility for the already-merged first consumer. Its checked tree must
# stay intact, without adding the new deployment tool to its production image.
BOOTSTRAP_TARGET = "0cf03966a06de3e3693b243193a5fbbbb5ab1575"
BOOTSTRAP = {
    "predecessor": "10a3f9c914c172074a52a639795b52e7445816d0",
    "before_schema": "22d33fe9a6799c95705f124379657ecabdb70cf3669286b7d512f4c214aba213",
    "after_schema": "6d809b142e72096f54cabe4900debe6750d3e9789edb35f5e32152fb4d82c799",
    "stage": "manual_wealth",
    "new_tables": ["manual_wealth_receipts"],
    "configuration": "manual_wealth_bridge",
}
BOOTSTRAP_TREE = "3497145b4913456fa831ca1559d69f2aec1c0f22"
STAGES = {"manual_wealth", "daily_state", "consumption", "b2"}
PROFILE = "pocs/poc03_mac_mini/shared-release.json"
API = "https://api.github.com/repos/song-buaa/WealthPilot"


def manifest(deploy, revision, tree, fetch=None):
    if revision == BOOTSTRAP_TARGET:
        deploy.require(tree == BOOTSTRAP_TREE, "BOOTSTRAP_TREE_MISMATCH")
        profile = BOOTSTRAP
    else:
        remote = (fetch or deploy.fetch)(f"{API}/contents/{PROFILE}?ref={revision}")
        deploy.require(remote.get("path") == PROFILE and remote.get("encoding") == "base64",
                       "INVALID_SHARED_RELEASE_PROFILE")
        encoded = "".join(remote["content"].splitlines())
        deploy.require(len(encoded) <= 4096, "SHARED_RELEASE_PROFILE_TOO_LARGE")
        profile = json.loads(base64.b64decode(encoded, validate=True))
    names = profile.get("new_tables")
    deploy.require(set(profile) == set(BOOTSTRAP) and profile["stage"] in STAGES
                   and profile["configuration"] in ("none", "manual_wealth_bridge")
                   and (profile["configuration"] == "none" or profile["stage"] == "manual_wealth")
                   and deploy.SHA.fullmatch(profile["predecessor"])
                   and all(re.fullmatch(r"[a-f0-9]{64}", profile[k]) for k in ("before_schema", "after_schema"))
                   and profile["before_schema"] != profile["after_schema"]
                   and isinstance(names, list) and len(names) <= 12
                   and all(re.fullmatch(r"[a-z][a-z0-9_]*", name) for name in names)
                   and len(set(names)) == len(names), "INVALID_SHARED_RELEASE_PROFILE")
    return profile


def check_window(require):
    now = dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))
    minute = now.hour * 60 + now.minute
    # Existing local scheduler windows: B-1/week, FX, Gmail, Guojin and accounts.
    windows = ((0,45), (460,510), (520,570), (685,735), (1030,1080), (1300,1340))
    require(not any(start <= minute < end for start, end in windows), "EXISTING_SCHEDULE_WINDOW")


def validate_plan(require, plan, profile):
    require(plan["schema"] == "wealthpilot." + profile["stage"] + "-migration.v1"
            and plan["old_schema_sha256"] == profile["before_schema"]
            and plan["target_schema_sha256"] == profile["after_schema"]
            and plan["portfolio_id"] == 1 and plan["corrections"] == [], "MIGRATION_PLAN_BINDING_MISMATCH")
    ddl = plan["ddl"]
    require(0 < len(ddl) <= 20 and all(re.match(r"^\s*CREATE\s+(?:(?:UNIQUE\s+)?INDEX|TABLE)\s+",
                                               statement, re.I) for statement in ddl),
            "ADDITIVE_TABLE_OR_INDEX_DDL_REQUIRED")
    target = plan["target_inventory"].copy()
    for table in profile["new_tables"]:
        require(table in target and target.pop(table)["rows"] == 0, "NEW_TABLE_NOT_EMPTY")
    require(target == plan["before_inventory"], "MIGRATION_OLD_INVENTORY_CHANGED")


class SharedRelease:
    def __init__(self, deploy, revision, proof, old, *, profile=None):
        self.deploy = deploy
        self.profile = profile if profile is not None else manifest(deploy, revision, proof["tree"])
        deploy.require(old == self.profile["predecessor"], "PRODUCTION_PREDECESSOR_CHANGED")
        check_window(deploy.require)
        self.revision = revision
        self.release = deploy.ROOT / "releases" / revision
        self.directory = deploy.ROOT / "diagnostics" / f"shared-release-{revision[:12]}"
        self.contract = deploy.ROOT / "config/database-contract.json"
        self.receipt = self.directory / "receipt.json"
        self.ddl_started = False
        self.bridge_installed = False

    def owner(self, *args, timeout=150):
        d = self.deploy
        return d.run("/usr/bin/sudo", "-n", "-H", "-u", d.USER, "--", "/usr/bin/env", "-i",
                     f"HOME={d.HOME}", "PATH=/usr/bin:/bin:/usr/sbin:/sbin",
                     "PYTHONDONTWRITEBYTECODE=1", "PYTHON_DOTENV_DISABLED=1",
                     str(self.release / "envs/business/bin/python"), "-EB", *map(str, args),
                     timeout=timeout).stdout

    def migrate(self, mode, *args):
        return self.owner(self.release / "code/scripts/migrate_b0_safety.py", mode,
                          "--stage", self.profile["stage"], "--database", self.deploy.DBS[0],
                          "--contract", self.contract, *args)

    def verify_closed(self):
        for db in self.deploy.DBS:
            paths = [str(db) + suffix for suffix in ("", "-wal", "-shm", "-journal")
                     if Path(str(db) + suffix).exists()]
            found = self.deploy.run("/usr/sbin/lsof", "-t", *paths, check=False)
            self.deploy.require(found.returncode in (0, 1) and not found.stdout.strip()
                                and not found.stderr.strip(), "DATABASE_CONNECTIONS_REMAIN")

    def preflight(self):
        d = self.deploy
        check_window(d.require)
        d.require(not self.directory.is_symlink()
                  and (not self.directory.exists() or
                       (self.directory.is_dir() and not any(self.directory.iterdir()))),
                  "MIGRATION_ALREADY_STARTED_REVIEW_RECEIPT")
        required = sum(p.stat().st_size for p in d.DBS) * 4 + 256 * 1024**2
        d.require(shutil.disk_usage(d.ROOT).free >= required, "SHARED_RELEASE_BACKUP_SPACE_REQUIRED")
        snapshot = self.release / "code/pocs/poc03_mac_mini/snapshot.py"
        self.owner(snapshot, "--help")
        if self.profile["configuration"] == "manual_wealth_bridge":
            self.bridge("preflight")

    def apply(self):
        self.verify_closed()
        self.owner("-c", "import os,sys; os.makedirs(sys.argv[1],0o700,exist_ok=True)", self.directory)
        self.owner("-c", "import shutil,sys; shutil.copy2(sys.argv[1], sys.argv[2])",
                   self.contract, self.directory / "database-contract.before.json")
        snapshot = self.release / "code/pocs/poc03_mac_mini/snapshot.py"
        for name, db in zip(("business", "e1"), self.deploy.DBS):
            backup = self.directory / f"{name}.backup.db"
            recovered = self.directory / f"{name}.restore-check.db"
            manifest_path = str(backup) + ".manifest.json"
            self.owner(snapshot, "backup", "--source", db, "--destination", backup)
            self.owner(snapshot, "verify", "--database", backup, "--manifest", manifest_path)
            self.owner(snapshot, "restore", "--backup", backup, "--target", recovered,
                       "--manifest", manifest_path, "--services-stopped")
            self.owner(snapshot, "verify", "--database", recovered, "--manifest", manifest_path)
        plan = self.directory / "plan.json"
        self.migrate("plan", "--plan", plan)
        service_uid = Path(self.deploy.HOME).stat().st_uid
        validate_plan(self.deploy.require, json.loads(self.deploy.bytes_for(plan, service_uid)), self.profile)
        self.verify_closed()
        self.ddl_started = True
        self.migrate("apply", "--plan", plan, "--backup", self.directory / "migration.backup.db",
                     "--receipt", self.receipt, "--writers-stopped")
        self.migrate("verify")

    def bridge(self, mode):
        if self.profile["configuration"] != "manual_wealth_bridge":
            return
        installed = self.deploy.TOOL / "manual_wealth_bridge.py"
        self.deploy.trusted(installed)
        self.owner(installed, mode, self.directory)
        self.bridge_installed = mode == "install"

    def allow_writers(self):
        self.migrate("mark-writers-enabled", "--receipt", self.receipt)

    def summary(self):
        return {"stage": self.profile["stage"], "old_schema": self.profile["before_schema"],
                "new_schema": self.profile["after_schema"], "backup_restore": "VERIFIED",
                "receipt": str(self.receipt)}
