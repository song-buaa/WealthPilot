"""Expose the deterministic S6 execution-plan calculation over MCP."""
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations


def register(server, security_meta):
    from backend.services.execution_plan.evaluation import PlanRequest, evaluate

    @server.tool(meta=security_meta,
        annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False,
                                    idempotent_hint=True, open_world_hint=False),
        description=(
            "Evaluate an investment execution plan for human review after the user specifies the goal "
            "or direction. Use for staged sizing, remaining progress, overlap or deadline checks, and "
            "comparison of supplied execution scenarios. Model one account, listing and currency per request. "
            "Use decimal strings and relative trading sessions. Starting quantity is before this task's fills. "
            "Use outstanding order quantities, prefer exact order and fill references, and use an empty list only "
            "when absence is confirmed. Set linked only when the evidence matches the same task and time window. "
            "For progress reuse existing read tools for inventory, executions and open orders as needed. "
            "Pass unknown coverage as null. Do not infer fills from position changes. Use net resources after "
            "freezes. Comparison restarts at the original baseline and assumes funding. Never order the gap. "
            "Preserve evidence scope and distinguish supplied assumptions, confirmed facts and future uncertainty. "
            "No account refresh, plan saving, research, or order actions."
        ))
    def evaluate_execution_plan(request: PlanRequest) -> dict:
        try:
            return evaluate(request)
        except ValueError:
            raise ToolError("EXECUTION_PLAN_INVALID") from None


def register_rebalance(server, security_meta, portfolio_id):
    from backend.services.execution_plan.rebalance import RebalanceRequest, evaluate_rebalance
    from backend.services.investment_policy.parser import PolicyError

    @server.tool(meta=security_meta,
        annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False,
                                    idempotent_hint=True, open_world_hint=False),
        description=(
            "Compare allocations of one all-in USD budget earmarked for the US equity ETF sleeve only. "
            "Use QQQ, VOO, SPMO USD market values at one basis including fills. Supply null for unknowns. "
            "Server reads ACTIVE targets. Use decimal fractions for proportional fee_rate and optional "
            "user band, never infer a band. Default buy only. Compare sales only on explicit request with "
            "band or deadline. A=target split, E=positive deficits, G=midpoint, F=full return. "
            "Allocation is original inclusive subcaps, locked unless adjustable. Quotes specify reference "
            "price, lot and flat fee per nonempty leg instead of proportional fees. limit_price caps buys, "
            "sell_floor constrains sales. Optional stress_price reprices buy-only scenarios. "
            "Funding is settled USD net of freezes. Supply verified same-task BUY fills and active remainders "
            "as SYMBOL:US with separate fee-inclusive costs, [] only for confirmed absence. No funding means "
            "hypothetical only. Preserve missing coverage. Check post-rounding gaps, not just residual cash. "
            "All inputs conditional. No sync, execution, research, persistence or actual sale proceeds."
        ))
    def evaluate_rebalance_budget(request: RebalanceRequest) -> dict:
        try:
            return evaluate_rebalance(request, portfolio_id=portfolio_id)
        except PolicyError:
            raise ToolError("ACTIVE_ETF_POLICY_UNAVAILABLE_OR_UNSUPPORTED") from None
        except (ArithmeticError, ValueError):
            raise ToolError("REBALANCE_BUDGET_INVALID") from None
