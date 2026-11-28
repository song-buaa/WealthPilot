"""S3 v1.1 annual economic and financing ledger. USD bn, bn shares, USD/share.
Pure immutable inputs; annual end-of-period events; no provider or trading access.
Not a company forecast, entitlement engine or tax return."""

from dataclasses import dataclass, asdict, replace
from math import isfinite
from typing import Optional

EPS = 1e-8


class InputError(ValueError):
    pass


def require(ok, msg):
    if not ok:
        raise InputError(msg)


def nn(x):
    return isinstance(x, (int, float)) and isfinite(x) and x >= 0


def close(a, b):
    if abs(a - b) > EPS * max(1, abs(a), abs(b)):
        raise ArithmeticError((a, b))


@dataclass(frozen=True)
class WC:
    ar: float
    inventory: float
    other_assets: float
    ap: float
    other_liabilities: float

    def value(self):
        require(
            all(nn(x) for x in asdict(self).values()),
            "WC components must be nonnegative stocks",
        )
        return (
            self.ar
            + self.inventory
            + self.other_assets
            - self.ap
            - self.other_liabilities
        )


@dataclass(frozen=True)
class Debt:
    id: str
    principal: float
    rate: float
    maturity: int
    kind: str = "fixed"  # fixed or floating; lease is purpose, not rate type
    purpose: str = "opening"  # opening, named, facility, lease
    prepay: bool = False  # only approved fee-free at par in T1
    spread: float = 0.0
    floor: float = 0.0
    cap: Optional[float] = None

    def coupon(self, index):
        if self.kind == "fixed":
            return self.rate
        return min(
            max(self.floor, index + self.spread),
            self.cap if self.cap is not None else float("inf"),
        )


@dataclass(frozen=True)
class Issue:
    id: str
    cash: float
    shares: float  # explicit cash and issued economic units; no inferred financing


@dataclass(frozen=True)
class Plan:
    year: int
    ebit: float
    op_cash_tax: float
    da: float
    sbc_expense: float
    other_operating_adjustment: float
    wc_end: Optional[WC]
    capex: float
    required_other: float
    award_gross: float
    award_withheld: float
    employee_tax_cash: float
    mandatory_distribution: float
    optional_distribution: float
    buyback_target: float
    buyback_price: float
    reserve: float
    cash_rate: float
    cash_income_tax: float
    shield_rate: float
    shieldable_interest: float
    index_rate: float
    facility_rate: float
    facility_outstanding_cap: float
    facility_annual_cap: float
    facility_maturity: int
    # optional leverage capacity, cap for all new generic facility debt after maturities; None = no claim of credit test
    max_total_debt: Optional[float] = None
    named_cash: float = (
        0.0  # non-financing cash receipt only; aggregate allowed only in legacy diagnostic
    )
    named_cash_id: Optional[str] = (
        None  # admitted nonfinancing event identifier for normal paths
    )
    named_issues: tuple[Issue, ...] = ()
    named_debt: tuple[Debt, ...] = ()  # cash financing, explicitly admitted
    leases: tuple[Debt, ...] = ()  # noncash lease asset/obligation pair
    lease_asset: float = 0.0
    scheduled_principal: tuple[
        tuple[str, float], ...
    ] = ()  # extra amortization before maturity
    # diagnostics only: keep original combined operating drain, do not pretend it is Delta WC
    legacy_cash_drain: Optional[float] = None
    evidence: str = "CONDITIONAL_RESEARCH"


@dataclass(frozen=True)
class State:
    year: int
    cash: float
    shares: float
    wc: Optional[WC]
    debts: tuple[Debt, ...]
    locked_funding: float = (
        0.0  # unspent named financing; usable only for necessary cash, never optional returns
    )


@dataclass(frozen=True)
class Result:
    status: str
    rows: tuple[dict, ...]
    state: Optional[State]
    failure: Optional[dict]
    terminal: None = None
    annual: None = None
    pv: None = None
    rank: None = None


def check_debt(d):
    require(
        bool(d.id) and nn(d.principal) and nn(d.rate) and d.maturity >= 1,
        "invalid debt",
    )
    require(
        d.kind in ("fixed", "floating")
        and d.purpose in ("opening", "named", "facility", "lease"),
        "invalid debt class",
    )
    require(
        isfinite(d.spread)
        and nn(d.floor)
        and (d.cap is None or nn(d.cap) and d.cap >= d.floor),
        "invalid floating terms",
    )


def run(start: State, plans: tuple[Plan, ...]) -> Result:
    require(
        start.year == 0 and nn(start.cash) and nn(start.shares) and start.shares > EPS,
        "invalid opening state",
    )
    for d in start.debts:
        check_debt(d)
    require(len({d.id for d in start.debts}) == len(start.debts), "duplicate debt ID")
    require(
        nn(start.locked_funding) and start.locked_funding <= start.cash,
        "bad opening restricted funding",
    )
    require(len(plans) > 0, "empty path")
    s = start
    rows = []
    seen = {d.id for d in s.debts}
    seen_issues = set()
    seen_cash = set()
    for p in plans:
        require(p.year == s.year + 1, "nonconsecutive year")
        scalars = [
            p.op_cash_tax,
            p.da,
            p.sbc_expense,
            p.capex,
            p.required_other,
            p.award_gross,
            p.award_withheld,
            p.employee_tax_cash,
            p.mandatory_distribution,
            p.optional_distribution,
            p.buyback_target,
            p.buyback_price,
            p.reserve,
            p.cash_rate,
            p.cash_income_tax,
            p.shield_rate,
            p.shieldable_interest,
            p.index_rate,
            p.facility_rate,
            p.facility_outstanding_cap,
            p.facility_annual_cap,
            p.named_cash,
            p.lease_asset,
        ]
        require(
            all(nn(x) for x in scalars)
            and isfinite(p.ebit)
            and isfinite(p.other_operating_adjustment),
            "bad numeric input",
        )
        require(
            p.cash_income_tax <= 1
            and p.shield_rate <= 1
            and p.award_withheld <= p.award_gross
            and p.buyback_price > 0,
            "invalid tax/share input",
        )
        require(p.facility_maturity > p.year, "facility maturity must follow issuance")
        require(
            p.evidence
            in ("CONDITIONAL_RESEARCH", "EVIDENCE_QUALIFIED", "LEGACY_DIAGNOSTIC"),
            "unknown evidence label",
        )
        if p.max_total_debt is not None:
            require(nn(p.max_total_debt), "bad debt ceiling")
        if p.named_cash > 0 and p.evidence != "LEGACY_DIAGNOSTIC":
            require(
                bool(p.named_cash_id) and p.named_cash_id not in seen_cash,
                "unidentified or repeated nonfinancing cash receipt",
            )
            seen_cash.add(p.named_cash_id)
        if p.legacy_cash_drain is None and (s.wc is None or p.wc_end is None):
            return Result(
                "INPUT_EVIDENCE_INSUFFICIENT",
                tuple(rows),
                None,
                dict(year=p.year, reason="operating WC stock missing"),
            )
        if p.legacy_cash_drain is not None:
            require(
                p.evidence == "LEGACY_DIAGNOSTIC"
                and isfinite(p.legacy_cash_drain)
                and p.wc_end is None,
                "legacy drain only allowed in isolated diagnostic",
            )
            delta_wc = None
            drain = p.legacy_cash_drain
        else:
            delta_wc = p.wc_end.value() - s.wc.value()
            drain = delta_wc
        # NOPAT cash tax excludes interest; SBC expense is already included in EBIT.
        fcff = (
            p.ebit
            - p.op_cash_tax
            + p.da
            - p.capex
            - drain
            + p.other_operating_adjustment
        )
        interest = sum(d.principal * d.coupon(p.index_rate) for d in s.debts)
        shield = min(interest, p.shieldable_interest) * p.shield_rate
        cash_interest = s.cash * p.cash_rate
        income_tax = cash_interest * p.cash_income_tax
        net_interest = cash_interest - income_tax - interest + shield
        amort = dict(p.scheduled_principal)
        require(
            len(amort) == len(p.scheduled_principal)
            and all(nn(v) for v in amort.values()),
            "duplicate/bad principal schedule",
        )
        require(set(amort) <= set(d.id for d in s.debts), "unknown principal ID")
        remain = []
        due = 0.0
        for d in s.debts:
            require(d.maturity >= p.year, "past due opening debt")
            require(
                amort.get(d.id, 0.0) <= d.principal + EPS,
                "amortization exceeds balance",
            )
            pay = d.principal if d.maturity == p.year else amort.get(d.id, 0.0)
            require(pay <= d.principal + EPS, "principal exceeds balance")
            due += pay
            if d.principal - pay > EPS:
                remain.append(replace(d, principal=d.principal - pay))
        for d in p.named_debt + p.leases:
            check_debt(d)
            require(
                d.id not in seen and d.maturity > p.year, "duplicate/new debt maturity"
            )
            seen.add(d.id)
            remain.append(d)
        require(
            all(d.purpose == "named" for d in p.named_debt)
            and all(d.purpose == "lease" for d in p.leases),
            "wrong financing bucket",
        )
        lease_add = sum(d.principal for d in p.leases)
        require(
            abs(lease_add - p.lease_asset) <= EPS,
            "lease asset must match noncash liability",
        )
        for x in p.named_issues:
            require(
                bool(x.id)
                and x.id not in seen_issues
                and nn(x.cash)
                and nn(x.shares)
                and x.cash > 0
                and x.shares > 0,
                "unidentified/invalid paid equity issue",
            )
            seen_issues.add(x.id)
        issue_cash = sum(x.cash for x in p.named_issues)
        issue_shares = sum(x.shares for x in p.named_issues)
        named_draw = sum(d.principal for d in p.named_debt)
        # All debt and equity receipts occur at end of year. Mandatory dividend only if frozen/contractually specified.
        ordinary_before = (
            s.cash
            - s.locked_funding
            + fcff
            + p.sbc_expense
            - p.employee_tax_cash
            + net_interest
            + p.named_cash
            - p.required_other
            - p.mandatory_distribution
            - due
        )
        restricted = s.locked_funding + issue_cash + named_draw
        locked_end = restricted - min(restricted, max(0.0, p.reserve - ordinary_before))
        before = ordinary_before + restricted
        outstanding = sum(d.principal for d in remain if d.purpose == "facility")
        total = sum(d.principal for d in remain)
        need = max(0.0, p.reserve - before)
        capacity = max(
            0.0, min(p.facility_annual_cap, p.facility_outstanding_cap - outstanding)
        )
        if p.max_total_debt is not None:
            capacity = min(capacity, max(0.0, p.max_total_debt - total))
        # Existing contractual debt is not cancelled by a cap; if total-debt covenant is breached stop explicitly.
        if (
            outstanding > p.facility_outstanding_cap + EPS
            or (p.max_total_debt is not None and total > p.max_total_debt + EPS)
            or need > capacity + EPS
        ):
            return Result(
                "FINANCING_LIMIT_BREACH",
                tuple(rows),
                None,
                dict(
                    year=p.year,
                    required_draw=need,
                    available_draw=capacity,
                    unfunded_gap=max(0.0, need - capacity),
                    opening_cash=s.cash,
                    pre_funding_cash=before,
                    reserve=p.reserve,
                    existing_facility=outstanding,
                    existing_total_debt=total,
                ),
            )
        draw = min(need, capacity)
        cash = before + draw
        if draw > EPS:
            ident = f"facility:{p.year}"
            require(ident not in seen, "duplicate facility ID")
            seen.add(ident)
            remain.append(
                Debt(
                    ident,
                    draw,
                    p.facility_rate,
                    p.facility_maturity,
                    purpose="facility",
                    prepay=True,
                )
            )
        # No optional distribution, debt prepayment, or buyback in a year with financing receipts. Conservative policy, not legal rule.
        funded = draw > EPS or named_draw > EPS or issue_cash > EPS
        prepaid = 0.0
        opt_div = 0.0
        bb = 0.0
        if not funded:
            # Only explicitly fee-free/prepayable facility debt first, then other explicitly approved tranches.
            order = sorted(
                remain, key=lambda d: (d.purpose != "facility", d.maturity, d.id)
            )
            remain = []
            for d in order:
                pay = (
                    min(d.principal, max(0.0, cash - p.reserve - locked_end))
                    if d.prepay
                    else 0.0
                )
                cash -= pay
                prepaid += pay
                if d.principal - pay > EPS:
                    remain.append(replace(d, principal=d.principal - pay))
            if sum(d.principal for d in remain if d.purpose == "facility") <= EPS:
                opt_div = min(
                    p.optional_distribution, max(0.0, cash - p.reserve - locked_end)
                )
                cash -= opt_div
                bb = min(p.buyback_target, max(0.0, cash - p.reserve - locked_end))
                cash -= bb
        shares = (
            s.shares
            + p.award_gross
            - p.award_withheld
            + issue_shares
            - bb / p.buyback_price
        )
        require(shares > EPS, "nonpositive share count")
        debt_end = sum(d.principal for d in remain)
        debt_start = sum(d.principal for d in s.debts)
        close(cash, before + draw - prepaid - opt_div - bb)
        close(debt_end, debt_start - due + named_draw + lease_add + draw - prepaid)
        close(
            shares,
            s.shares
            + p.award_gross
            - p.award_withheld
            + issue_shares
            - bb / p.buyback_price,
        )
        require(
            cash >= p.reserve - EPS
            and locked_end <= cash + EPS
            and (not funded or bb <= EPS and opt_div <= EPS),
            "capital allocation invariant",
        )
        rows.append(
            dict(
                year=p.year,
                evidence=p.evidence,
                opening_cash=s.cash,
                opening_debt=debt_start,
                opening_shares=s.shares,
                opening_locked_funding=s.locked_funding,
                closing_locked_funding=locked_end,
                delta_wc=delta_wc,
                legacy_cash_drain=p.legacy_cash_drain,
                fcff=fcff,
                sbc_addback=p.sbc_expense,
                award_gross=p.award_gross,
                award_withheld=p.award_withheld,
                employee_tax_cash=p.employee_tax_cash,
                interest_pre_tax=interest,
                tax_shield=shield,
                cash_interest=cash_interest,
                cash_interest_tax=income_tax,
                net_interest=net_interest,
                mandatory_other=p.required_other,
                mandatory_distribution=p.mandatory_distribution,
                optional_distribution=opt_div,
                principal_due=due,
                named_cash=p.named_cash,
                named_cash_id=p.named_cash_id,
                named_debt=named_draw,
                named_equity=issue_cash,
                named_equity_shares=issue_shares,
                lease_add=lease_add,
                facility_draw=draw,
                prepay=prepaid,
                buyback=bb,
                closing_cash=cash,
                closing_debt=debt_end,
                facility_outstanding=sum(
                    d.principal for d in remain if d.purpose == "facility"
                ),
                closing_shares=shares,
                reserve=p.reserve,
                closing_debts=[asdict(d) for d in sorted(remain, key=lambda d: d.id)],
            )
        )
        s = State(
            p.year,
            cash,
            shares,
            p.wc_end,
            tuple(sorted(remain, key=lambda d: d.id)),
            locked_end,
        )
    return Result("LEDGER_FEASIBLE_RESEARCH_ONLY", tuple(rows), s, None)
