"""Private handoff from the frozen indicator process to the S2 host.

The operator must bind the same private directory to both processes. File
digests detect corruption. The directory trusts its OS owner; a receipt never
supplies account identity, funding, broker authority or an order.
"""
from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile

from app.shared_sqlite import private_file

from .s2_astar import HOUR, METHOD, POOL, Plan
from .s2_runtime import observe_live_prefix
from .spot_sizing import fingerprint, number

SCHEMA = "wp.s2.frozen-indicator.v1"
MAX_BYTES = 32_768


def _path(folder, decision):
    directory = Path(folder).absolute()
    info = directory.stat()
    if (directory.resolve(strict=True) != directory or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700
            or type(decision) is not int or decision <= 0 or decision % HOUR):
        raise ValueError("S2_SIGNAL_PRIVATE_PATH_OR_CLOCK")
    return directory / f"{decision}.json"


def publish_frozen_input(folder, detector, inputs, *, decision, clock):
    """Use verified prior prefixes and original minute receipts in the 0.7.0 process."""
    path = _path(folder, decision)
    if (not decision + 120_000 <= clock() < decision + 180_000
            or not inputs or not inputs.keys() <= POOL | {"BTC"}):
        raise ValueError("S2_SIGNAL_PUBLICATION_UNQUALIFIED")
    observations = {}
    for asset, (before, receipt) in sorted(inputs.items()):
        plan = observe_live_prefix(detector, before, receipt, asset=asset, decision=decision, clock=clock)
        observations[asset] = {
            "minute_sha256": receipt["sha256"],
            "acquired_at": receipt["observed"],
            "plan": asdict(plan) if plan is not None else None,
        }
    published_at = clock()
    if not decision + 120_000 <= published_at < decision + 180_000:
        raise ValueError("S2_SIGNAL_PUBLICATION_UNQUALIFIED")
    payload = dict(schema=SCHEMA, method=METHOD, decision=decision, published_at=published_at,
                   observations=observations)
    with NamedTemporaryFile(dir=path.parent) as stream:
        stream.write(json.dumps(payload | {"content_sha256": fingerprint(payload)}).encode())
        stream.flush()
        os.fsync(stream.fileno())
        if not published_at <= clock() < decision + 180_000:
            raise ValueError("S2_SIGNAL_PUBLICATION_UNQUALIFIED")
        os.link(stream.name, path)
    return payload


def _hex(value, size):
    return isinstance(value, str) and len(value) == size and all(c in "0123456789abcdef" for c in value)


def read_frozen_input(folder, decision, now, *, require_full=False):
    """Read only during dispatch. Blank qualified observations are distinct from missing input."""
    path = _path(folder, decision)
    if type(now) is not int or not decision + 180_000 <= now < decision + 240_000:
        raise ValueError("S2_SIGNAL_DISPATCH_UNQUALIFIED")
    with private_file(path, 0o600).open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("S2_SIGNAL_TOO_LARGE")
    payload = json.loads(raw)
    if (not isinstance(payload, dict) or payload.pop("content_sha256", None) != fingerprint(payload)
            or payload.get("schema") != SCHEMA or payload.get("method") != METHOD
            or payload.get("decision") != decision):
        raise ValueError("S2_SIGNAL_RECEIPT_CHANGED")
    published_at = payload["published_at"]
    observations = payload["observations"]
    if (type(published_at) is not int or not decision + 120_000 <= published_at < decision + 180_000
            or not isinstance(observations, dict) or not observations or not observations.keys() <= POOL | {"BTC"}):
        raise ValueError("S2_SIGNAL_PUBLICATION_UNQUALIFIED")
    if require_full and set(observations) != POOL | {'BTC'}:
        raise ValueError('S2_SIGNAL_COVERAGE_UNKNOWN')
    plans = []
    for asset, observation in observations.items():
        acquired = observation["acquired_at"]
        if (type(acquired) is not int or not decision <= acquired <= published_at
                or not _hex(observation["minute_sha256"], 64)):
            raise ValueError("S2_SIGNAL_SOURCE_UNQUALIFIED")
        if observation["plan"] is None:
            continue
        plan = Plan(**observation["plan"])
        expected_id = sha256(f"{asset}:{decision}:Astar".encode()).hexdigest()[:24]
        if (asset not in POOL or plan.asset != asset or plan.decision != decision
                or plan.sample_id != expected_id or not _hex(plan.prefix, 64)
                or type(plan.observed) is not int
                or not max(decision + 120_000, acquired) <= plan.observed <= published_at
                or not number(plan.stop) > number(plan.entry) > number(plan.take) > 0):
            raise ValueError("S2_SIGNAL_PLAN_UNQUALIFIED")
        plans.append(plan)
    return sorted(plans, key=lambda plan: plan.sample_id)
