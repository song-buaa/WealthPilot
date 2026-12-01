"""Explicit MCP adapter for the signed, fixed-universe S3 v1.1 archive."""

from hashlib import sha256

from backend.services import quality_valuation_research as archive, s3_v11_report
from backend.services.s3_v11 import model, research

METHOD = "v1.1"
SYMBOLS = tuple(f"{ticker}:US" for ticker in model.SYMS)


def bundle_path(root, artifact_id):
    path = root / artifact_id / "bundle.json"
    if path.parent.is_symlink():
        raise ValueError("S3_ARTIFACT_INVALID")
    return path


def read(root, artifact_id, bundle):
    payload = bundle["payload"]
    parent_id = payload["parent_artifact_id"]
    path = bundle_path(root, artifact_id)
    if parent_id is None:
        verification = research.replay(path)
        receipt_id = None
    else:
        # References originate in a hash-verified bundle. Validate before path resolution.
        if not isinstance(parent_id, str) or len(parent_id) != 64 or any(
            char not in "0123456789abcdef" for char in parent_id
        ):
            raise ValueError("S3_ARTIFACT_INVALID")
        receipt_id = research.PRICE_RECEIPT_ID
        verification = research.replay(
            path, bundle_path(root, parent_id), bundle_path(root, receipt_id)
        )

    result = payload["result"]
    operating = (archive.read_bundle(bundle_path(root, parent_id))["payload"]["result"]
                 if parent_id else result)
    valuation = result["valuation"]
    report = s3_v11_report.render(result, operating)
    reading = {
        "version": s3_v11_report.VERSION,
        "artifact_id": artifact_id,
        "sha256": sha256(report.encode("utf-8")).hexdigest(),
    }
    reference = s3_v11_report.reference()
    reading["ab_attribution"] = s3_v11_report.attribution(operating, reference)
    reading["d10"] = {key: reference["d10"][key]
                      for key in ("artifact_id", "result_sha256", "origin", "count")}
    reading["settlement_status_labels"] = {
        **s3_v11_report.STATUS, "UNKNOWN": "UNKNOWN（证据不足或数值未提供）",
    }
    reading["reference_sha256"] = archive.digest(reference)

    def compact(case):
        return {key: value for key, value in case.items()
                if key not in {"rows", "tail_rows", "economic_tail_details", "adapter_details"}}

    cards = [dict(card, signed_close_usd=model.PRICE[card["symbol"].removesuffix(":US")],
                  channels={key: compact(case) for key, case in card["channels"].items()})
             for card in result["cards"]]
    professional_result = {key: value for key, value in result.items()
                           if key not in {"cards", "valuation", "v1_0"}}
    professional_result.update(
        cards=cards,
        reading_view=reading,
        summary=valuation["summary"],
        common={name: {symbol: {k: case[k] for k in ("M", "E", "scope", "quality", "failure")}
                       for symbol, case in cases.items()} for name, cases in valuation["common"].items()},
        alternatives=[compact(case) for case in valuation["alternatives"]],
        level_1_reprice={"GOOG:US": "CLOSED", "META:US": "CLOSED"},
        real_distributions="UNKNOWN_NO_VERIFIED_HOLDER_ENTITLEMENT",
    )
    return dict(
        synthetic=False, scenario="company_pool_research", status="partial",
        issues=["S3_V11_SIGNED_FROZEN_SCOPE", "REAL_HOLDER_DISTRIBUTIONS_UNVERIFIED"],
        queried_at=result["decision_at"], conclusion=report,
        intent=dict(symbols=list(SYMBOLS), method=METHOD),
        professional_result=professional_result,
        evidence=dict(artifact_id=artifact_id, verification=verification,
                      parent_artifact_id=parent_id, price_receipt_artifact_id=receipt_id,
                      signed_baseline_artifact_id=research.A_ID,
                      method_files=payload["method_files"], full_result_sha256=archive.digest(result)),
        scope=dict(mode="SIGNED_FROZEN_RESEARCH", holdings_used=False,
                   company_priority_is_not_portfolio_allocation=True),
        data_quality=dict(maturity="RESEARCH_ONLY", evidence_cutoff=research.ORIGIN.isoformat()),
        limitations=["Signed eight-security historical scenario only.",
                     "Real holder cash requires verified security class, ex-date, record date, "
                     "actual payment and holder entitlement. Signed annual cash is a scenario proxy.",
                     "Only the signed original close receipt qualifies for fixed-endpoint settlement."],
        execution_authorized=False, order_created=False,
    )


def start(request, root):
    if request.parent_artifact_id is None:
        frozen = research.freeze(root, baseline_path=bundle_path(root, research.A_ID))
    else:
        parent_path = bundle_path(root, request.parent_artifact_id)
        parent = archive.read_bundle(parent_path)
        if parent["artifact_id"] != request.parent_artifact_id:
            raise ValueError("S3_ARTIFACT_INVALID")
        if parent["payload"]["result"]["method_version"] != research.VERSION:
            raise ValueError("S3_V11_ROOT_ARTIFACT_REQUIRED")
        research.replay(parent_path)
        frozen = research.freeze(
            root, parent_path=parent_path, receipt_path=bundle_path(root, research.PRICE_RECEIPT_ID)
        )
    artifact_id = frozen["artifact_id"]
    return read(root, artifact_id, archive.read_bundle(bundle_path(root, artifact_id)))
