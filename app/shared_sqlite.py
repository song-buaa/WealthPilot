"""Opt-in local WAL contract. No business calculations or schema migrations.

The private receipt binds a live file, schema and portfolio, not
its changing contents. It is an operator boundary, not protection against a
malicious process running as the same OS user. Backup hashes remain immutable.
"""
from contextlib import closing
import ctypes
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
from uuid import UUID

LEGACY_SCHEMA = "wealthpilot.shared-sqlite.v1"
STABLE_SCHEMA = "wealthpilot.shared-sqlite.v2"


def require(condition, code):
    if not condition:
        raise ValueError(code)


def private_file(path, mode=None):
    path = Path(path).absolute()
    require(not path.is_symlink() and path.resolve(strict=True) == path,
            "SHARED_PATH_SYMLINK_REFUSED")
    info = path.stat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and
            info.st_mode & 0o077 == 0, "SHARED_PRIVATE_OWNER_REQUIRED")
    if mode is not None:
        require(stat.S_IMODE(info.st_mode) == mode, "SHARED_DATABASE_MODE_0600_REQUIRED")
    return path


def schema_digest(connection):
    rows = connection.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master "
        "WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name").fetchall()
    return hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()


class _AttrList(ctypes.Structure):
    # Darwin <sys/attr.h>, struct attrlist.
    _fields_ = [("bitmapcount", ctypes.c_uint16), ("reserved", ctypes.c_uint16),
                ("commonattr", ctypes.c_uint32), ("volattr", ctypes.c_uint32),
                ("dirattr", ctypes.c_uint32), ("fileattr", ctypes.c_uint32),
                ("forkattr", ctypes.c_uint32)]


def _stable_identity(path):
    if sys.platform != "darwin":
        raise ValueError("SHARED_STABLE_IDENTITY_UNAVAILABLE")
    get_attributes = ctypes.CDLL(None, use_errno=True).fgetattrlist
    get_attributes.argtypes = (ctypes.c_int, ctypes.POINTER(_AttrList),
                               ctypes.c_void_p, ctypes.c_size_t, ctypes.c_ulong)
    get_attributes.restype = ctypes.c_int

    def attribute(fd, attrs, error):
        # Each reply starts with a uint32 length followed by a uuid_t or timespec.
        raw = ctypes.create_string_buffer(20)
        status = get_attributes(fd, ctypes.byref(attrs), raw, len(raw), 0)
        require(status == 0 and int.from_bytes(raw.raw[:4], sys.byteorder) == len(raw), error)
        return raw.raw[4:]

    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1,
                "SHARED_DATABASE_IDENTITY_MISMATCH")
        volume = UUID(bytes=attribute(fd, _AttrList(5, 0, 0, 0x80040000, 0, 0, 0),
                                      "SHARED_VOLUME_UUID_UNAVAILABLE"))  # ATTR_VOL_INFO | ATTR_VOL_UUID
        created = attribute(fd, _AttrList(5, 0, 0x00000200, 0, 0, 0, 0),
                            "SHARED_BIRTHTIME_UNAVAILABLE")  # ATTR_CMN_CRTIME
        seconds = int.from_bytes(created[:8], sys.byteorder, signed=True)
        nanoseconds = int.from_bytes(created[8:], sys.byteorder, signed=True)
        require(volume.int != 0, "SHARED_VOLUME_UUID_UNAVAILABLE")
        require(seconds > 0 and 0 <= nanoseconds < 1_000_000_000, "SHARED_BIRTHTIME_UNAVAILABLE")
        return {"volume_uuid": str(volume), "inode": info.st_ino,
                "birthtime_ns": seconds * 1_000_000_000 + nanoseconds}
    finally:
        os.close(fd)


def binding_fields(database, *, legacy_identity=None):
    path = private_file(database, 0o600)
    info = path.stat()
    fields = {"schema": LEGACY_SCHEMA, "file_identity": [info.st_dev, info.st_ino]}
    if sys.platform == "darwin":
        fields.update(schema=STABLE_SCHEMA, stable_file_identity=_stable_identity(path))
        # The original pair is an opaque input to historical Policy proofs.
        # It does not grant access to the database.
        if legacy_identity is not None:
            fields["file_identity"] = legacy_identity
    return fields


def load_contract(path):
    path = private_file(path)
    contract = json.loads(path.read_text())
    require(contract.get("schema") in (LEGACY_SCHEMA, STABLE_SCHEMA) and
            contract.get("mode") == "shared_wal" and
            type(contract.get("portfolio_id")) is int and contract["portfolio_id"] > 0,
            "SHARED_CONTRACT_INVALID")
    history = contract.get("file_identity")
    require(isinstance(history, list) and len(history) == 2 and all(type(i) is int for i in history),
            "SHARED_CONTRACT_INVALID")
    return contract


def check_file(database, contract):
    path = private_file(database, 0o600)
    require(str(path) == contract["database_path"], "SHARED_DATABASE_PATH_MISMATCH")
    parent = path.parent.stat()
    require(parent.st_uid == os.getuid() and stat.S_IMODE(parent.st_mode) == 0o700,
            "SHARED_DIRECTORY_MODE_0700_REQUIRED")
    info = path.stat()
    if contract["schema"] == STABLE_SCHEMA:
        require(info.st_nlink == 1 and _stable_identity(path) == contract.get("stable_file_identity"),
                "SHARED_DATABASE_IDENTITY_MISMATCH")
    else:
        require(contract["schema"] == LEGACY_SCHEMA and [info.st_dev, info.st_ino] == contract["file_identity"],
                "SHARED_DATABASE_IDENTITY_MISMATCH")
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(path) + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            try:
                private_file(sidecar)
            except FileNotFoundError:
                # SQLite may unlink transient sidecars on the last close while
                # another connection is being validated. Only tolerate absence;
                # a dangling/replaced symlink must still fail closed.
                require(not sidecar.is_symlink(), "SHARED_PATH_SYMLINK_REFUSED")
    return path


def check_connection(connection, contract, *, integrity=False):
    require(connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal",
            "SHARED_WAL_REQUIRED")
    require(schema_digest(connection) == contract["schema_sha256"], "SHARED_SCHEMA_MISMATCH")
    require(connection.execute("SELECT id FROM portfolios WHERE id=?",
                               (contract["portfolio_id"],)).fetchone() is not None,
            "SHARED_PORTFOLIO_MISSING")
    if integrity:
        require(connection.execute("PRAGMA integrity_check").fetchall() == [("ok",)],
                "SHARED_INTEGRITY_FAILED")


def verify(database, contract_path, *, connection=None, integrity=False):
    contract = load_contract(contract_path)
    path = check_file(database, contract)
    if connection is not None:
        check_connection(connection, contract, integrity=integrity)
    else:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            check_connection(conn, contract, integrity=integrity)
    check_file(database, contract)
    return contract


def writer_connection(database, contract_path):
    """Explicit existing-file RW connection for the one restricted Web writer.

    SQLite serializes short write transactions. No auto-creation, init_db or
    journal-mode changes here; prepare-shared performs the controlled cutover.
    """
    contract = load_contract(contract_path)
    path = check_file(database, contract)
    conn = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True,
                           timeout=5, check_same_thread=False)
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=FULL")
        check_connection(conn, contract)
        check_file(database, contract)
        return conn
    except Exception:
        conn.close()
        raise
