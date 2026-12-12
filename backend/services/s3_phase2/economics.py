"""Deterministic economic functions from S3 Phase 2 Round 3.1."""
from itertools import permutations

CASES = ("cautious", "base", "optimistic")
CASH = "CASH_ZERO"
REINVEST = "COMMON_IB01_REINVESTMENT"
MODES = (CASH, REINVEST)

def returns(price, wealth):
    multiple = wealth / price
    return dict(wealth=wealth, cumulative=multiple - 1, annual=multiple ** 0.2 - 1)


def bond(price, profile, case_index, initial_shift=0):
    """Mark an accumulating fund at the start of each year, then accrue net carry."""
    start_yield = profile['ytm']
    unshocked_rates = [start_yield, *profile['roll'][case_index]]
    duration, fee = profile['duration'], profile['fee']
    previous_yield = start_yield
    capital = price
    rows = []
    for year, rate in enumerate(unshocked_rates, 1):
        annual_yield = rate + initial_shift
        change = annual_yield - previous_yield
        mark = 1 - duration * change
        net_carry = 1 + annual_yield - fee
        factor = mark * net_carry
        if mark <= 0 or net_carry <= 0:
            raise ValueError('duration proxy outside positive-factor domain')
        rows.append(dict(year=year, opening_nav=capital, preceding_yield=previous_yield,
                         gross_carry_yield=annual_yield, yield_change=change,
                         mark_factor=mark, net_carry_factor=net_carry, total_factor=factor,
                         closing_nav=capital * factor))
        capital *= factor
        previous_yield = annual_yield
    settlement = returns(price, capital)
    return dict(status='ACCUMULATING_CONDITIONAL_ROLL_PROXY', price=price,
                original_yield=start_yield, initial_parallel_shift=initial_shift,
                duration_years=duration, annual_fee=fee, cash_distributions=[0]*5,
                currency='USD', rows=rows, modes={mode:settlement for mode in MODES})


def dividend_settlement(price, capital, distributions, benchmark_factors):
    cash_account = 0.0
    for factor, distribution in zip(benchmark_factors, distributions, strict=True):
        cash_account = cash_account * factor + distribution
    return dict(terminal_capital=capital, terminal_distribution_account=cash_account,
                **returns(price, capital+cash_account))


def etf(price, growth, multiple, fee, cash_yield, reinvestment, *, cash_is_gross=False):
    """Separate capital, cash and fee placement. A net cash proxy incurs no separate fee."""
    capital = price
    rows, paid = [], []
    for year in range(1, 6):
        gross_capital = capital * (1 + growth)
        total_fee = gross_capital * fee
        if cash_is_gross:
            gross_distribution = gross_capital * cash_yield
            fee_on_cash = min(gross_distribution, total_fee)
            dividend = gross_distribution - fee_on_cash
        else:
            fee_on_cash = 0.0
            dividend = (gross_capital-total_fee) * cash_yield
        fee_on_capital = total_fee - fee_on_cash
        closing = gross_capital - fee_on_capital
        rows.append(dict(year=year, opening_capital=capital, gross_capital=gross_capital,
                         total_fee=total_fee, fee_on_capital=fee_on_capital, fee_on_cash=fee_on_cash,
                         net_distribution=dividend, closing_capital=closing))
        capital = closing
        paid.append(dividend)
    terminal = capital * multiple
    return dict(price=price, annual_capital_growth=growth, terminal_multiple_ratio=multiple,
                fund_fee=fee, cash_yield=cash_yield, cash_is_gross_sensitivity=cash_is_gross,
                terminal_capital=terminal, distributions=paid, rows=rows,
                modes={CASH:dividend_settlement(price,terminal,paid,[1]*5),
                       REINVEST:dividend_settlement(price,terminal,paid,reinvestment)})


def meituan(case, operating_ev, inputs, overlay):
    i = CASES.index(case)
    liquidity = inputs['q3_cash_billion_rmb'] + inputs['q3_short_term_treasury_billion_rmb']
    recoverable = liquidity * overlay['recover_liquidity'][i]
    floor = overlay['cash_reserve'][i]
    debt_leases = sum(inputs['q3_borrowings_and_notes_billion_rmb']) + sum(inputs['q3_leases_billion_rmb'])
    units = sum(inputs['nov_issued_shares_classes']) * (1+overlay['dilution'][i])/1e9
    def residual(delta):
        if operating_ev is None:
            return None
        return operating_ev + max(0.0, recoverable + delta - floor) - debt_leases
    equity = residual(0)
    return dict(case=case, status='BOUNDED_OPERATING_EV_RESIDUAL_DIAGNOSTIC',
                operating_ev_rmb_bn=operating_ev, recoverable_opening_cash_rmb_bn=recoverable,
                cash_floor_rmb_bn=floor, eligible_opening_cash_rmb_bn=max(0,recoverable-floor),
                opening_debt_and_leases_rmb_bn=debt_leases, assumed_shares_bn=units,
                static_equity_residual_rmb_bn=equity,
                static_residual_rmb_per_assumed_share=equity/units if equity is not None else None,
                five_year_cumulative_fcf_rmb_bn=None, annual=None, exact_cross_asset_spread=None,
                minimum_net_cash_delta_before_floor_binds_rmb_bn=floor-recoverable,
                sensitivity_unit_rmb_bn=10,
                sensitivity_basis='UNSCALED_UNIT_WHAT_IF_NET_CHANGE_IN_RECOVERABLE_CASH_NOT_FCF_RANGE',
                sensitivity=[dict(net_recoverable_cash_delta_rmb_bn=x, residual_rmb_bn=residual(x))
                             for x in (-10,0,10)],
                missing_fcf_terms={
                    'cash_tax_and_operating_cash_conversion':None, 'working_capital':None,
                    'capex_and_cash_opex_separation':None, 'incremental_keeta_net_cash_uses':None,
                    'lease_cash_and_financing_rollforward':None, 'strategic_investments_and_cash_access':None})


def attribution(fund_parameters, reference_factors, reference, comparator, mode):
    """Average marginal effects over all factor orders, conserving the exact base spread."""
    keys = tuple(fund_parameters[reference])
    base, target = fund_parameters[comparator], fund_parameters[reference]
    def value(p):
        return etf(1, p['growth'], p['multiple'], p['fee'], p['cash_yield'], reference_factors)['modes'][mode]['annual']
    contribution = dict.fromkeys(keys, 0.0)
    orders = tuple(permutations(keys))
    for order in orders:
        state = dict(base)
        previous = value(state)
        for key in order:
            state[key] = target[key]
            current = value(state)
            contribution[key] += (current-previous)/len(orders)
            previous = current
    return dict(advantage=value(target)-value(base), contributions=contribution,
                basis='SHAPLEY_EXACT_FOUR_FACTOR_CONDITIONAL_ATTRIBUTION')
