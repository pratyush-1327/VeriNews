"""Shared evaluation metrics for VeriNews verification benchmarks.

Computes raw harm-aligned match rate alongside the UNVERIFIED abstention-penalized
resolution score U(lambda), where UNVERIFIED outputs receive fractional utility
(1 - lambda) (default lambda = 0.5) because they abstain instead of providing
a decisive TRUE/FAKE/MISLEADING/SATIRE determination.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

CATEGORIES = ["TRUE", "FAKE", "MISLEADING", "SATIRE", "UNVERIFIED"]


def compute_verification_metrics(
    results: list[dict[str, Any]],
    abstention_penalty: float = 0.5,
) -> dict[str, Any]:
    """Compute harm-aligned match rate and UNVERIFIED-penalized resolution utility."""
    if not 0.0 <= abstention_penalty <= 1.0:
        raise ValueError("abstention_penalty must lie in [0.0, 1.0]")

    total = len(results)
    if total == 0:
        return {
            "total": 0,
            "abstention_penalty": abstention_penalty,
            "raw_passed": 0,
            "raw_accuracy_pct": 0.0,
            "decisive_passed": 0,
            "unverified_passed": 0,
            "penalized_score": 0.0,
            "penalized_utility_pct": 0.0,
            "decisive_coverage_pct": 0.0,
            "per_category": {},
        }

    abstention_credit = 1.0 - abstention_penalty
    raw_passed = 0
    decisive_passed = 0
    unverified_passed = 0
    penalized_score = 0.0

    per_category: dict[str, dict[str, Any]] = {
        c: {
            "count": 0,
            "raw_passed": 0,
            "penalized_score": 0.0,
            "mean_truth_score": 0.0,
            "_score_sum": 0.0,
        }
        for c in CATEGORIES
    }

    for row in results:
        cat = row["category"]
        pred = row["verdict"]
        expected = row.get("expected", [cat])
        is_match = pred in expected
        is_unverified = pred == "UNVERIFIED"

        if is_match:
            raw_passed += 1

        if is_match and not is_unverified:
            decisive_passed += 1
            row_credit = 1.0
        elif is_match and is_unverified:
            unverified_passed += 1
            row_credit = abstention_credit
        else:
            row_credit = 0.0

        penalized_score += row_credit

        row["accurate"] = is_match
        row["penalized_credit"] = row_credit
        row.pop("strict_accurate", None)
        row.pop("utility_coarse", None)
        row.pop("utility_strict", None)

        bucket = per_category.setdefault(
            cat,
            {
                "count": 0,
                "raw_passed": 0,
                "penalized_score": 0.0,
                "mean_truth_score": 0.0,
                "_score_sum": 0.0,
            },
        )
        bucket["count"] += 1
        bucket["raw_passed"] += int(is_match)
        bucket["penalized_score"] += row_credit
        bucket["_score_sum"] += float(row.get("truth_score", 0.0))

    active_cats = [c for c, b in per_category.items() if b["count"] > 0]
    tp = {c: 0 for c in active_cats}
    fp = {c: 0 for c in active_cats}
    fn = {c: 0 for c in active_cats}

    for row in results:
        cat = row["category"]
        pred = row["verdict"]
        expected = row.get("expected", [cat])
        if pred in expected:
            mapped_pred = cat
        elif pred in ("FAKE", "MISLEADING") and "FAKE" in tp and cat != "FAKE":
            mapped_pred = "FAKE"
        else:
            mapped_pred = pred

        if mapped_pred == cat:
            tp[cat] += 1
        else:
            fn[cat] += 1
            if mapped_pred in fp:
                fp[mapped_pred] += 1

    f1_sum = 0.0
    for cat in active_cats:
        bucket = per_category[cat]
        p = tp[cat] / (tp[cat] + fp[cat]) if (tp[cat] + fp[cat]) else 0.0
        r = tp[cat] / (tp[cat] + fn[cat]) if (tp[cat] + fn[cat]) else 0.0
        f1 = (2 * p * r / (p + r)) if (p + r) else 0.0
        bucket["precision_pct"] = p * 100.0
        bucket["recall_pct"] = r * 100.0
        bucket["f1_pct"] = f1 * 100.0
        f1_sum += f1

    macro_f1_pct = (f1_sum / len(active_cats) * 100.0) if active_cats else 0.0

    for bucket in per_category.values():
        n = bucket["count"]
        score_sum = bucket.pop("_score_sum")
        bucket["raw_pct"] = (bucket["raw_passed"] / n * 100.0) if n else 0.0
        bucket["penalized_pct"] = (bucket["penalized_score"] / n * 100.0) if n else 0.0
        bucket["mean_truth_score"] = (score_sum / n) if n else 0.0

    return {
        "total": total,
        "abstention_penalty": abstention_penalty,
        "raw_passed": raw_passed,
        "raw_accuracy_pct": raw_passed / total * 100.0,
        "decisive_passed": decisive_passed,
        "unverified_passed": unverified_passed,
        "penalized_score": penalized_score,
        "penalized_utility_pct": penalized_score / total * 100.0,
        "decisive_coverage_pct": decisive_passed / total * 100.0,
        "macro_f1_pct": macro_f1_pct,
        "per_category": per_category,
    }


def print_metrics_summary(
    title: str,
    metrics: dict[str, Any],
    avg_live_ms: float,
    avg_cache_ms: float,
    cache_hits: int,
) -> None:
    """Print the UNVERIFIED-penalized evaluation breakdown to stdout."""
    total = metrics["total"]
    pen = metrics["abstention_penalty"]
    print("=" * 80)
    print(f" {title}")
    print("=" * 80)
    print(f" Claims Evaluated:               {total}")
    print(
        f" Penalized System Score (U):     {metrics['penalized_score']:.1f}/{total} "
        f"({metrics['penalized_utility_pct']:.1f}%, UNVERIFIED penalty lambda={pen:.2f})"
    )
    print(
        f" Decisive Verified Coverage:     {metrics['decisive_passed']}/{total} "
        f"({metrics['decisive_coverage_pct']:.1f}%)"
    )
    print(
        f" Raw Classification Match:       {metrics['raw_passed']}/{total} "
        f"({metrics['raw_accuracy_pct']:.1f}%) | Macro-F1: {metrics['macro_f1_pct']:.1f}%"
    )
    print(
        f" Redis Cache Hit Rate:           {cache_hits}/{total} "
        f"({(cache_hits/total*100) if total else 0:.1f}%)"
    )
    print(f" Average Live RAG Pipeline:      {avg_live_ms:.1f} ms")
    print(f" Average Redis Cache Speed:      {avg_cache_ms:.2f} ms")
    print("-" * 80)
    for cat, stats in metrics["per_category"].items():
        n = stats["count"]
        if n == 0:
            continue
        print(
            f"   {cat:<10} | Raw: {stats['raw_passed']:2d}/{n:2d} ({stats['raw_pct']:5.1f}%) "
            f"| U: {stats['penalized_pct']:5.1f}% "
            f"| F1: {stats.get('f1_pct', 0.0):5.1f}% "
            f"| MeanScore: {stats['mean_truth_score']:5.1f}%"
        )
    print("=" * 80)


def enrich_report_payload(
    report: dict[str, Any],
    abstention_penalty: float = 0.5,
) -> dict[str, Any]:
    """Attach computed penalized utility metrics to a benchmark report payload."""
    results = report.get("results", [])
    metrics = compute_verification_metrics(results, abstention_penalty=abstention_penalty)
    updated = {
        "timestamp": report.get("timestamp", ""),
        **({"dataset": report["dataset"]} if "dataset" in report else {}),
        "total": metrics["total"],
        "passed": metrics["raw_passed"],
        "accuracy_pct": metrics["raw_accuracy_pct"],
        "macro_f1_pct": metrics["macro_f1_pct"],
        "abstention_penalty": metrics["abstention_penalty"],
        "penalized_score": metrics["penalized_score"],
        "penalized_utility_pct": metrics["penalized_utility_pct"],
        "decisive_passed": metrics["decisive_passed"],
        "decisive_coverage_pct": metrics["decisive_coverage_pct"],
        "avg_live_ms": report.get("avg_live_ms", 0.0),
        "avg_cache_ms": report.get("avg_cache_ms", 0.0),
        "per_category": metrics["per_category"],
        "results": results,
    }
    return updated


def recompute_report_file(
    json_path: str | Path,
    title: str,
    abstention_penalty: float = 0.5,
    write: bool = False,
) -> dict[str, Any]:
    """Recompute penalized utility metrics on an existing JSON file without hitting APIs."""
    path = Path(json_path)
    report = json.loads(path.read_text(encoding="utf-8"))
    enriched = enrich_report_payload(report, abstention_penalty=abstention_penalty)
    if write:
        payload = json.dumps(enriched, indent=2) + "\n"
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
                tmp_file.write(payload)
            os.replace(tmp_name, path)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    results = enriched.get("results", [])
    cache_hits = sum(1 for r in results if r.get("cached"))
    metrics = compute_verification_metrics(results, abstention_penalty=abstention_penalty)
    print_metrics_summary(
        title=title,
        metrics=metrics,
        avg_live_ms=float(enriched.get("avg_live_ms", 0.0)),
        avg_cache_ms=float(enriched.get("avg_cache_ms", 0.0)),
        cache_hits=cache_hits,
    )
    return enriched
