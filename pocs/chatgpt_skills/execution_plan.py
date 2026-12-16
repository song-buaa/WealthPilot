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
