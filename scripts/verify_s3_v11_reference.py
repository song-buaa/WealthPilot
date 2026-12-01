#!/usr/bin/env python3
"""Compare frozen v1.1 system results with the signed, independently run oracle."""

import argparse
import json
from datetime import datetime
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
from math import isclose
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def compare(actual, expected, label):
    if type(actual) in (int, float) and type(expected) in (int, float):
        if not isclose(actual, expected, abs_tol=1e-9, rel_tol=0):
            raise ValueError(f"{label}: {actual} versus {expected}")
    elif type(actual) is not type(expected):
        raise ValueError(f"{label}: type mismatch")
    elif isinstance(actual, dict):
        if actual.keys() != expected.keys():
            raise ValueError(f"{label}: keys mismatch")
        return sum(
            compare(value, expected[key], f"{label}/{key}")
            for key, value in actual.items()
        )
    elif isinstance(actual, list):
        if len(actual) != len(expected):
            raise ValueError(f"{label}: length mismatch")
        return sum(
            compare(a, b, f"{label}/{i}")
            for i, (a, b) in enumerate(zip(actual, expected))
        )
    elif actual != expected:
        raise ValueError(f"{label}: value mismatch")
    return 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference", type=Path, help="Verified review_r2_1 directory")
    parser.add_argument("parent", type=Path, help="v1.1 frozen parent bundle.json")
    parser.add_argument("--child", type=Path, help="v1.1 child bundle.json")
    args = parser.parse_args()

    from backend.services.quality_valuation_research import digest, read_bundle
    from backend.services.s3_v11 import model, research

    if research.replay(args.parent)["verified"] is not True:
        raise ValueError("PARENT_REPLAY_FAILED")
    parent = read_bundle(args.parent)
    parent_result = parent["payload"]["result"]
    oracle = json.loads((args.reference / "output" / "t5_results.json").read_text())
    oracle.pop("status")
    t3 = json.loads((args.reference / "reference" / "t3_results.json").read_text())
    oracle["terminal_diagnostics"] = {
        key: t3[key] for key in ("grid", "sensitivity", "reverse")
    }
    matched = compare(parent_result["valuation"], oracle, "valuation")
    receipt = {"parent_verified": True, "reference_leaves": matched}

    if args.child:
        child = read_bundle(args.child)
        payload = child["payload"]
        if payload["parent_artifact_id"] != parent["artifact_id"]:
            raise ValueError("CHILD_PARENT_MISMATCH")
        computed = research.result(
            parent_result["v1_0"], parent=parent_result, receipt=payload["receipt"]
        )
        if digest(computed) != digest(payload["result"]):
            raise ValueError("CHILD_REPLAY_FAILED")
        # Oracle belongs to the separate verified handoff, never to the product package.
        source = args.reference / "reference" / "t5_reprice.py"
        if sha256(source.read_bytes()).hexdigest() != (
            "65359ac83c23965acb45afd556d8089a441260645d3dc10df6802b6f29b1b695"
        ):
            raise ValueError("REFERENCE_REPRICE_HASH_MISMATCH")
        spec = spec_from_file_location("signed_t5_reprice", source)
        oracle_reprice = module_from_spec(spec)
        spec.loader.exec_module(oracle_reprice)

        cutoff = datetime.fromisoformat(computed["decision_at"])
        values = computed["valuation"]
        channel_count = 0
        for child_paths, reference_paths in (
            (values["triples"], oracle["triples"]),
            (values["common"], oracle["common"]),
            (
                {"META": dict(enumerate(values["alternatives"]))},
                {"META": dict(enumerate(oracle["alternatives"]))},
            ),
        ):
            for key, paths in child_paths.items():
                for case, path in paths.items():
                    reference = reference_paths[key][case]
                    symbol = path["symbol"]
                    for channel in ("M", "E"):
                        answer = oracle_reprice.reprice(
                            reference,
                            channel,
                            model.PRICE[symbol],
                            cutoff,
                            model.DIV[symbol],
                        )
                        marks = path[channel]
                        for field in ("annual", "pv", "terminal"):
                            compare(
                                marks[field],
                                answer[field],
                                f"{key}/{case}/{channel}/{field}",
                            )
                        channel_count += 1
        receipt.update(
            child_math_verified=True,
            owner_receipt_revalidated_by_cli=False,
            reprice_channels=channel_count,
            parent_artifact=parent["artifact_id"],
            child_artifact=child["artifact_id"],
        )
    print(json.dumps(receipt, ensure_ascii=False, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
