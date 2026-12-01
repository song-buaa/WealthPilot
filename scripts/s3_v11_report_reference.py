"""Export the public-disclosure reading inputs from two verified historical artifacts."""
import argparse
import json
from pathlib import Path

from backend.services import quality_valuation_research as archive
from backend.services.s3_v11 import research
from backend.services.s3_v11_report import D10_ID


def build(baseline_path, d10_path):
    old = archive.read_bundle(baseline_path)
    d10 = archive.read_bundle(d10_path)
    if old["artifact_id"] != research.A_ID or d10["artifact_id"] != D10_ID:
        raise ValueError("REPORT_REFERENCE_REQUIRES_SIGNED_ARTIFACTS")
    a = old["payload"]["result"]
    d = d10["payload"]["result"]
    cards = {}
    for card in a["cards"]:
        symbol = card["symbol"]
        quality = a["quality_dossier"][symbol]
        cards[symbol] = {
            "dimensions": quality["dimensions"],
            "sources": quality["sources"],
            "quality_version": quality["version"],
            "floors": {
                key: {k: value[k] for k in ("status", "reason", "rule_version") if k in value}
                for key, value in card["quality"]["floors"].items()
            },
        }
        if symbol == "TSLA:US":
            ext = card["positive_optional_research"]
            cards[symbol]["extended_annual"] = {
                name: value["annualized_return"] for name, value in ext["scenarios"].items()
            }
            cards[symbol]["sources"].update(ext["proof"])
    return {
        "baseline": old["artifact_id"], "cards": cards,
        "d10": {"artifact_id": d10["artifact_id"], "result_sha256": archive.digest(d),
                "origin": d["decision_at"], "count": d["path_count"],
                "groups": [{k: v for k, v in g.items() if k != "rows"} for g in d["groups"]]},
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("baseline", "d10", "output"):
        parser.add_argument(field, type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(build(args.baseline, args.d10), indent=2,
                                    ensure_ascii=False, sort_keys=True) + "\n")
