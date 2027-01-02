"""Project read-only Owner evidence into the S2 entry gate; no credential or network access."""
from .m6_monthly import CapitalMovement
from .s2_astar import MANUAL_PREFUND, MANUAL_PREFUND_CAP, MANUAL_PREFUND_SOURCE, METHOD, ORDER_OPERATIONS, POOL, qualified_cash
from .s2_runtime import contract_grid, m6_priority
from .spot_sizing import fingerprint, number

# One shared cutoff for settlement, allocation and ENTRY. Never renew it on readback.
FUNDING_WINDOW_MS = 10_000

SCHEMA = "wp.s2.owner-input.v1"
SLEEVES = ("spot", "earn", "um")


def _digest(value):
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def _bind(proof, source, owner, now, policy_ref, authority_ref):
    if (proof["schema"] != SCHEMA or proof["issuer"] != source or proof["owner"] != owner
            or proof["method"] != METHOD or proof["policy_ref"] != policy_ref
            or proof["authority_ref"] != authority_ref or proof["complete"] is not True
            or type(proof["observed_at"]) is not int or not 0 <= now - proof["observed_at"] <= FUNDING_WINDOW_MS):
        raise ValueError("S2_OWNER_EVIDENCE_UNQUALIFIED")


def _require_authority(owner, authority, now):
    if not authority or authority.get("owner", owner) != owner:
        raise ValueError("S2_INDEPENDENT_AUTHORITY_REQUIRED")
    if (authority["method"] != METHOD or authority["portfolio_id"] != owner[0]
            or authority["account"] != owner[1] or authority["enabled"] is not True
            or not authority["approved_at"] <= now < authority["expires_at"]
            or not _digest(authority["policy_ref"]) or not _digest(authority["authorization_ref"])):
        raise ValueError("S2_INDEPENDENT_AUTHORITY_REQUIRED")


def quant_receipt_ref(native):
    """Bind the observed extra bit to the existing native evidence, never to a UI input."""
    return fingerprint(["R07.3_QUANT_GET", native["owner"], native["authority_ref"], native["policy_ref"],
                        native["observed_at"], native["receipts_digest"], native["history_digest"], True])


def verified_quant_cut(native):
    if native["transfer_allowed"] is False:
        return "quant_scope_ref" not in native
    return (native["transfer_allowed"] is True and _digest(native.get("quant_scope_ref"))
            and native["quant_scope_ref"] == quant_receipt_ref(native)
            and native["credential_source"] == "BINANCE_QUANT" and native["credential_source_verified"] is True)


def project_entry_book(owner, *, now, authority, native, allocation):
    """Bind the same account, policy, approval, clock and native snapshot in both books."""
    _require_authority(owner, authority, now)
    mode = authority.get("funding_mode")
    if mode not in (None, MANUAL_PREFUND):
        raise ValueError("S2_FUNDING_AUTHORITY_UNQUALIFIED")
    manual = mode == MANUAL_PREFUND
    if manual and (authority.get("source") != MANUAL_PREFUND_SOURCE
                   or authority.get("operations") != list(ORDER_OPERATIONS)):
        raise ValueError("S2_FUNDING_AUTHORITY_UNQUALIFIED")
    policy_ref, auth_ref = authority["policy_ref"], authority["authorization_ref"]
    _bind(native, "4.1", owner, now, policy_ref, auth_ref)
    _bind(allocation, "4.5", owner, now, policy_ref, auth_ref)
    native_digest = fingerprint(native)
    if (allocation["native_digest"] != native_digest or allocation["observed_at"] < native["observed_at"]
            or allocation["native_at"] != native["observed_at"] or native["denomination"] != "USDT"):
        raise ValueError("S2_CROSS_OWNER_SNAPSHOT_MISMATCH")
    transfer = native["transfer_allowed"]
    if manual:
        if not verified_quant_cut(native):
            raise ValueError("S2_QUANT_SCOPE_NOT_VERIFIED")
        if transfer:
            from .s2_wallet_roll import _scope
            _scope(owner, now, authority)
    elif transfer is not True or "quant_scope_ref" in native:
        raise ValueError("S2_VENUE_QUALIFICATION_MISSING")
    if (native["identity_verified"] is not True or native.get("credential_source") != "BINANCE_QUANT"
            or native.get("credential_source_verified") is not True
            or native.get("connect_reachable") is not True or native.get("region_product_eligible") is not True
            or native["withdrawals_enabled"] is not False
            or native["futures_allowed"] is not True
            or native["hedge"] is not True or native["multi_asset"] is not False
            or native["orders_complete"] is not True or native["position_complete"] is not True
            or native["history_complete"] is not True):
        raise ValueError("S2_VENUE_QUALIFICATION_MISSING")
    if (allocation["settled_complete"] is not True or allocation["risk_passed"] is not True
            or (not manual and allocation["m6_pending"] is not False) or native["inflight"] is not False):
        raise ValueError("S2_SHARED_RISK_OR_SETTLEMENT_UNQUALIFIED")
    gap = allocation["m6_gap"]
    if (manual and gap is None and allocation.get("m6_gap_status") == "NOT_DUE"
            and not m6_priority(now, "0", allocation["m6_pending"])):
        # The 4.5 proof has already bound the current M6 reserve and clock.
        # Unknown current funding is deliberately not encoded as NOT_DUE.
        gap = "0"
    m6_gap = None if manual and gap is None else number(gap)
    if set(native["wallet_settled"]) != set(SLEEVES) or set(allocation["shared_sleeves"]) != set(SLEEVES):
        raise ValueError("S2_WALLET_SCOPE_MISMATCH")
    sleeves = {name: number(allocation["shared_sleeves"][name]) for name in SLEEVES}
    if any(sleeves[name] > number(native["wallet_settled"][name]) for name in SLEEVES):
        raise ValueError("S2_WALLET_SCOPE_MISMATCH")
    events = [CapitalMovement(**row) for row in allocation["capital_events"]]
    opening = [e for e in events if e.kind == "OPENING_ALLOCATION"]
    if (allocation["capital_basis"] != "QUALIFIED_EXTERNAL_NET_CONTRIBUTIONS"
            or allocation["capital_complete"] is not True or not _digest(allocation["opening_evidence_sha256"])
            or not opening or any(e != opening[0] for e in opening)
            or any(e.settled is not True or type(e.effective_at) is not int
                   or not 0 <= e.effective_at <= native["observed_at"] for e in events)):
        raise ValueError("S2_EXTERNAL_CAPITAL_UNQUALIFIED")
    if any(e.effective_at < opening[0].effective_at for e in events):
        raise ValueError("S2_EXTERNAL_CAPITAL_UNQUALIFIED")
    occupied = allocation["occupied_s2"]
    if set(occupied) != set(native["occupied_s2"]) or not set(occupied) <= POOL or len(occupied) > 4:
        raise ValueError("S2_OCCUPANCY_UNQUALIFIED")
    if any(number(occupied[a], positive=True) < number(native["occupied_s2"][a], positive=True) for a in occupied):
        raise ValueError("S2_OCCUPANCY_UNQUALIFIED")
    gross = number(allocation["shared_settled"])
    m6 = number(allocation["m6_reserved"])
    other = number(allocation["withheld"])
    if m6 + other > gross:
        raise ValueError("S2_SHARED_ALLOCATION_MISMATCH")
    cap = authority["cap_usdt"]
    if cap is None and (manual or authority.get("budget_basis") != "QUALIFIED_SHARED_SETTLED_USDT"):
        raise ValueError("S2_FUNDING_AUTHORITY_UNQUALIFIED")
    principal, eligible = qualified_cash(
        events, now=native["observed_at"], independent_cap=gross if cap is None else cap,
        strategy_settled=gross, spot_eligible=sleeves["spot"], flexible_principal=sleeves["earn"],
        um_owned=sleeves["um"], m6_reserved=m6, withheld=other, settled_complete=True,
    )
    excluded_symbols = set()
    if manual:
        foreign = native.get("non_s2_um_positions")
        if native.get("non_s2_um_excluded") is not True or not isinstance(foreign, list):
            raise ValueError("S2_NON_STRATEGY_UM_UNQUALIFIED")
        # An accounting exclusion alone does not stop a cross position from
        # sharing the same native wallet or an isolated position from auto-adding.
        for position in foreign:
            if (not isinstance(position, dict) or not isinstance(position.get("symbol"), str)
                    or not position["symbol"].endswith("USDT") or position.get("margin_type") != "ISOLATED"
                    or position.get("auto_add_margin") is not False
                    or not number(position.get("isolated_wallet_usdt", "0"))):
                raise ValueError("S2_NON_STRATEGY_UM_MARGIN_UNSEGREGATED")
            excluded_symbols.add(position["symbol"][:-4])
        if not _digest(allocation.get("prefund_settlement_sha256")):
            raise ValueError("S2_PREFUND_SETTLEMENT_UNQUALIFIED")
        um_free = number(native.get("um_available"))
        if um_free > number(native["wallet_settled"]["um"]):
            raise ValueError("S2_PREFUND_SETTLEMENT_UNQUALIFIED")
        # Native free can include the unrelated pre-transfer wallet balance.
        um_free = min(um_free, sleeves["um"])
        eligible = min(eligible, sleeves["um"], MANUAL_PREFUND_CAP)
        if not um_free:
            eligible = number(0)
    venue_at = native["venue_observed_at"]
    if type(venue_at) is not int or not 0 <= now - venue_at <= 60_000:
        raise ValueError("S2_VENUE_CLOCK_UNQUALIFIED")
    venue = contract_grid(
        native["symbols"], native["configurations"], identity=True, hedge=True, multi_asset=False,
        futures=True, transfer=native["transfer_allowed"], transfer_required=not manual,
        authorization=authority, at=now, observed_at=venue_at,
    )
    for asset in excluded_symbols & venue.keys():
        venue[asset]["gate"] = "NON_STRATEGY_POSITION"
    book = {
        "authority": authority, "venue": venue, "occupied": occupied,
        "principal": str(principal), "eligible_cash": str(eligible), "m6_gap": None if m6_gap is None else str(m6_gap),
        "m6_pending": allocation["m6_pending"], "risk_passed": True, "reconciled": True, "paused": False,
    }
    if manual:
        book["available_after_reservations"] = str(um_free)
    provenance = {"schema": SCHEMA, "method": METHOD, "native_digest": native_digest,
                  "capital_digest": fingerprint(allocation), "as_of_ms": native["observed_at"]}
    if manual and not occupied and allocation["m6_pending"] is False:
        # 4.5 specifies cash free of all S2 reserves. Account-wide free UM,
        # gifts or another strategy's margin cannot qualify a return.
        idle = number(allocation.get("s2_idle_returnable_usdt", "0"))
        if idle > min(um_free, sleeves["um"]):
            raise ValueError("S2_PREFUND_RETURN_UNQUALIFIED")
        provenance["m6_idle_returnable"] = str(min(idle, number(cap), MANUAL_PREFUND_CAP))
    # Shared cash is spendable for ENTRY only after native UM settlement.
    # Keep the older attribution and signal gates even with the new receipt.
    import os
    from .s2_shared_entry import PIN, FIELD, settled
    if manual and os.environ.get(PIN) and not occupied:
        seal = settled(owner,now,authority,native,allocation)
        book["eligible_cash"] = book["available_after_reservations"] = seal["cap"]
        provenance[FIELD] = seal
    return book, provenance


def bind_entry_reader(owner, *, clock, authority_read, native_read, allocation_read, signal_read):
    """Bind qualified private readers to the scheduler's existing input_at hook."""
    def input_at(decision, now):
        try:
            authority = authority_read(owner, now)
            _require_authority(owner, authority, clock())
            native = native_read(owner, authority)
            allocation = allocation_read(owner, authority, native)
            at = clock()
            book, provenance = project_entry_book(
                owner, now=at, authority=authority, native=native, allocation=allocation,
            )
            if m6_priority(at, book["m6_gap"], book["m6_pending"]):
                if authority.get("funding_mode") == MANUAL_PREFUND:
                    return [], book | {"owner_evidence": provenance}
                return None
            if not number(book["principal"]) or not number(book["eligible_cash"]):
                return ([], book | {"owner_evidence": provenance}) if authority.get("funding_mode") == MANUAL_PREFUND else None
            plans = list(signal_read(decision, now))
            done = clock()
            if (not plans and authority.get("funding_mode") != MANUAL_PREFUND
                    or any(not 0 <= done - receipt["observed_at"] <= FUNDING_WINDOW_MS for receipt in (native, allocation))):
                return None
        except (OSError, ValueError, TypeError, ArithmeticError, KeyError):
            return None
        return plans, book | {"owner_evidence": provenance}

    return input_at
