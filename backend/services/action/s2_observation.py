"""Default-off hourly evidence on the existing scheduler, with no execution runtime."""
from datetime import datetime, timezone
from hashlib import sha256
import importlib.util
import json
import logging
import os
from pathlib import Path
import stat
import subprocess
import sys
import time

from app.shared_sqlite import private_file
from .s2_astar import DETECTOR, HOUR, PARAMETERS, POOL
from .s2_signal_input import publish_frozen_input, read_frozen_input

LOG = logging.getLogger('uvicorn.error.s2_observe')
PUBLIC_FEED = "0e26768dac4169cb01f416492fd4bee48cbb4590dcfae42d9af3b9013704e321"
SCOPE = POOL | {"BTC"}
ROOT = Path.home() / "Library" / "WealthPilotS8"
SOURCE = ROOT / "r36"
FOLDER = ROOT / "s2-observe"


def milliseconds():
    return time.time_ns() // 1_000_000


def check_dir(folder):
    info = folder.stat()
    if (folder.resolve(strict=True) != folder or info.st_uid != os.getuid()
            or not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError("S2_OBSERVER_PATH_UNQUALIFIED")


def load_detector():
    """Only the approved detector and its original private environment."""
    check_dir(SOURCE)
    check_dir(SOURCE / "hourly")
    import talib
    if talib.__version__ != "0.7.0":
        raise ValueError("S2_INDICATOR_VERSION")
    path = SOURCE / "strategy.py"
    for source, digest in ((path, DETECTOR), (SOURCE / "parameters.json", PARAMETERS)):
        if sha256(private_file(source, 0o600).read_bytes()).hexdigest() != digest:
            raise ValueError("S2_METHOD_CHANGED")
    spec = importlib.util.spec_from_file_location("s2_pinned_strategy", path)
    detector = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(detector)
    return detector


def capture(folder, source, detector, *, decision, clock, sleep):
    """Capture before the original R3.6 update, never reconstruct earlier signals."""
    start = clock()
    if not decision <= start < decision + 120_000 or decision % HOUR:
        raise ValueError("S2_OBSERVER_PREFIX_LATE")
    check_dir(folder)
    check_dir(source)
    if folder == source:
        raise ValueError("S2_OBSERVER_PATH_UNQUALIFIED")
    before = {}
    for asset in sorted(SCOPE):
        bars = json.loads(private_file(source / f"{asset}.hours.json", 0o600).read_bytes())
        detector.validate(bars, 721)
        # The existing source and archived_delta both allow a bounded catch-up.
        # Only the fresh decision's own complete receipt can bridge a missing hour.
        span = decision - (bars[-1]["t"] + HOUR)
        if span % HOUR or not HOUR <= span <= 24*HOUR:
            raise ValueError("S2_OBSERVER_PREFIX_STALE")
        before[asset] = bars
    captured = clock()
    if not start <= captured < decision + 120_000:
        raise ValueError("S2_OBSERVER_PREFIX_LATE")
    inputs = {}
    while len(inputs) != len(SCOPE):
        now = clock()
        if now < captured or now >= decision + 170_000:
            raise ValueError("S2_OBSERVER_INCOMPLETE")
        if now >= decision + 120_000:
            for asset in sorted(SCOPE - inputs.keys()):
                path = source / f"{asset}-{decision}.delta.json"
                try:
                    item = json.loads(private_file(path, 0o600).read_bytes())
                except FileNotFoundError:
                    continue
                at = datetime.fromisoformat(item["observed"])
                if at.utcoffset() is None:
                    raise ValueError("S2_OBSERVER_LOCAL_CLOCK")
                item["observed"] = int(at.timestamp() * 1000)
                if not captured <= item["observed"] <= clock():
                    raise ValueError("S2_OBSERVER_CLOCK_CONFLICT")
                inputs[asset] = before[asset], item
        if len(inputs) < len(SCOPE):
            sleep(max(.1, min(1., (decision + 120_000 - now) / 1000)))
    return publish_frozen_input(folder, detector, inputs, decision=decision, clock=clock)


def indicator_worker():
    # The host supplies no account, database, proxy, key, paper plan or model input.
    decision = int(sys.argv[1])
    capture(FOLDER, SOURCE / "hourly", load_detector(), decision=decision,
            clock=milliseconds, sleep=time.sleep)


def produce():
    """Run in the original pinned interpreter without changing the app's indicator libraries."""
    now = milliseconds()
    decision = now // HOUR * HOUR
    try:
        if not 60_000 <= now - decision < 120_000:
            raise ValueError("S2_OBSERVER_PREFIX_LATE")
        check_dir(SOURCE)
        FOLDER.mkdir(mode=0o700, exist_ok=True)
        check_dir(FOLDER)
        code = Path(__file__).resolve().parents[3]
        site = Path(sys.prefix) / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
        bootstrap = (
            "import sys;sys.path.extend(sys.argv[2:]);"
            "from backend.services.action.s2_observation import indicator_worker;indicator_worker()"
        )
        result = subprocess.run(
            [str(SOURCE / "env/bin/python"), "-I", "-B", "-c", bootstrap, str(decision),
             str(code), str(code / "backend"), str(site)],
            cwd=SOURCE, env={"PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8"},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=(decision + 180_000 - now) / 1000, check=False,
        )
        if result.returncode:
            raise ValueError("S2_OBSERVER_INPUT_UNKNOWN")
        LOG.info("component=s2_observe decision=%d code=PUBLISHED", decision)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        LOG.warning("component=s2_observe decision=%d code=PUBLICATION_UNKNOWN", decision)


def _local_warmup(market, now):
    """Validate the complete scope before treating any one symbol as available."""
    rows = market.get("per_asset")
    observed = market["observed"]
    unavailable = {}
    if (type(rows) is not dict or set(rows) != SCOPE
            or set(market) != {"version","observed","feed","assets","per_asset","live_route",
                               "hard_fault","storage_ok","armed"}
            or market.get("live_route") != ["market","public"]
            or market.get("hard_fault") is not False or market.get("storage_ok") is not True
            or market.get("armed") is not True):
        raise ValueError("S2_OBSERVER_FAULT")
    for asset, row in rows.items():
        if type(row) is not dict or set(row) != {"mark","trade","depth","since","cause"}:
            raise ValueError("S2_OBSERVER_FAULT")
        if row["cause"] not in ("START","DEPTH_IDLE","MARK_IDLE"):
            raise ValueError("S2_OBSERVER_FAULT")
        stamps = [row[k] for k in ("mark","trade","depth")]
        if any(t is not None and (type(t) is not int or not 0 < t <= observed+1000) for t in stamps):
            raise ValueError("S2_OBSERVER_FAULT")
        since = row["since"]
        if since is None:
            unavailable[asset] = row["cause"]
        elif type(since) is not int or not 0 < since <= observed or None in stamps:
            raise ValueError("S2_OBSERVER_FAULT")
        elif observed-since < 60_000:
            unavailable[asset] = "WARMING"
        elif now-row["depth"] > 5000 or now-row["mark"] > 5000:
            unavailable[asset] = "STALE"
    if "BTC" in unavailable or POOL <= unavailable.keys():
        raise ValueError("S2_OBSERVER_NOT_WARM")
    return unavailable


def check_stream(now, *, read_clock=None):
    """Market continuity only. No paper equity, fees, orders or owner facts."""
    # Selection is by installed source, never by picking the better result.
    independent = FOLDER / "live-market.json"
    if (FOLDER/".s2-feed.lock").exists() or independent.exists() or independent.is_symlink():
        check_dir(FOLDER)
        market = json.loads(private_file(independent, 0o600).read_bytes())
        # A producer can atomically replace the receipt between clock() and
        # read_bytes(). Validate against actual completion, never a grace offset.
        if read_clock is not None:
            end = read_clock()
            if type(end) is not int or end < now or end//HOUR != now//HOUR:
                raise ValueError("S2_OBSERVER_INCOMPLETE")
            now = end
        if (type(market) is not dict or type(market.get("version")) is not int or market["version"] not in (1,2)
                or market.get("assets") != sorted(SCOPE) or market.get("feed") != PUBLIC_FEED
                or type(market.get("observed")) is not int
                or not 0 <= now-market["observed"] <= 5000):
            raise ValueError("S2_OBSERVER_NOT_WARM")
        if market["version"] == 2:
            return _local_warmup(market, now)
        if type(market.get("healthy_since")) is not int or market["healthy_since"] <= 0:
            raise ValueError("S2_OBSERVER_NOT_WARM")
        health = market | {"observed": datetime.fromtimestamp(market["observed"]/1000, tz=timezone.utc).isoformat()}
    else:
        health = json.loads(private_file(SOURCE / "state/live-health.json", 0o600).read_bytes())
    if not isinstance(health, dict):
        raise ValueError("S2_OBSERVER_FAULT")
    stamp = datetime.fromisoformat(health["observed"])
    if (stamp.utcoffset() is None or not 0 <= now - int(stamp.timestamp() * 1000) <= 15_000
            or health["hard_fault"] is not False or health["storage_ok"] is not True
            or type(health["live_route"]) is not list or len(health["live_route"]) != 2
            or set(health["live_route"]) != {"market", "public"}):
        raise ValueError("S2_OBSERVER_FAULT")
    if (health.get("armed") is not True or type(health.get("healthy_since")) is not int
            or int(stamp.timestamp() * 1000) - health["healthy_since"] < 60_000
            or health.get("rewarm") != [] or any(
                type(health.get(label)) is not int or health[label] != len(SCOPE)
                for label in ("trade", "mark", "depth"))):
        raise ValueError("S2_OBSERVER_NOT_WARM")


def require_entry_market(asset, at):
    """Re-read for the exact opening at reservation and immediately before transport."""
    if asset not in POOL or asset in (check_stream(at, read_clock=milliseconds) or {}):
        raise ValueError("S2_OBSERVER_NOT_WARM")


def _hour_evidence(decision, now, read_clock):
    """Shared signal_read boundary. No missing evidence can become an empty plan."""
    plans = read_frozen_input(FOLDER, decision, now, require_full=True)
    at = milliseconds()
    unavailable = check_stream(at, read_clock=read_clock) or {}
    if not now <= at <= milliseconds() < decision + 240_000:
        raise ValueError("S2_OBSERVER_INCOMPLETE")
    return plans, unavailable


def read_current_hour(decision, now, *, read_clock=None):
    plans, unavailable = _hour_evidence(decision, now, read_clock)
    # Never erase an actual candidate from the diagnostic record or replay
    # a missed hour. All 21 original frozen receipts remain mandatory.
    if unavailable and plans:
        qualified = [p for p in plans if p.asset not in unavailable]
        if not qualified:
            raise ValueError("S2_OBSERVER_NOT_WARM")
        plans = qualified
    return plans


def inspect_hour():
    """Record qualification and faults independently. Never forward a plan to the broker."""
    now = milliseconds()
    decision = now // HOUR * HOUR
    try:
        plans = read_frozen_input(FOLDER, decision, now, require_full=True)
        if not decision + 180_000 <= milliseconds() < decision + 240_000:
            raise ValueError("S2_OBSERVER_INCOMPLETE")
        verdict = "CANDIDATE" if plans else "NO_SETUP"
        LOG.info("component=s2_observe decision=%d code=%s coverage=%d candidates=%d",
                 decision, verdict, len(SCOPE), len(plans))
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
        verdict = "SOURCE_UNKNOWN"
        LOG.warning("component=s2_observe decision=%d code=SOURCE_UNKNOWN", decision)
    try:
        check_stream(milliseconds())
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        LOG.error("component=s2_observe decision=%d code=STREAM_UNQUALIFIED", decision)
    return verdict


def register_observation(scheduler, *, inspect=inspect_hour):
    """The private scheduler consumes the same hour itself, without the OFF inspector."""
    jobs = [(produce, 1)]
    if inspect is not None:
        jobs.append((inspect, 3))
    for fn, minute in jobs:
        scheduler.add_job(fn, "cron", minute=minute, second=5, timezone="UTC",
                          id="s2_observation_" + fn.__name__, replace_existing=True,
                          max_instances=1, coalesce=True, misfire_grace_time=5)
