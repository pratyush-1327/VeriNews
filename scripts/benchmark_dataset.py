#!/usr/bin/env python3
"""VeriNews 50-Claim Public Dataset Benchmark (FEVER v1.0 Sample).

Loads the 50 curated FEVER claims stored in backend/data/fever_dataset_50.json,
verifies every claim via POST /api/v1/verify (storing dossiers in PostgreSQL + Redis),
checks GET /api/v1/verify/dataset persistence, and saves metrics to
scripts/benchmark_dataset_results.json.
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path

try:
    from benchmark_metrics import (
        compute_verification_metrics,
        enrich_report_payload,
        print_metrics_summary,
        recompute_report_file,
    )
except ImportError:
    from scripts.benchmark_metrics import (
        compute_verification_metrics,
        enrich_report_payload,
        print_metrics_summary,
        recompute_report_file,
    )

ROOT = Path(__file__).resolve().parent.parent
BASE_URL = os.environ.get("BASE_URL", "http://localhost:8000")
DATASET_JSON = next(
    (
        p
        for p in (
            ROOT / "backend" / "data" / "fever_dataset_50.json",
            ROOT / "data" / "fever_dataset_50.json",
        )
        if p.exists()
    ),
    ROOT / "backend" / "data" / "fever_dataset_50.json",
)
DEFAULT_DATASET_REPORT_PATH = Path(__file__).resolve().parent / "benchmark_dataset_results.json"


def run_dataset_benchmark(abstention_penalty: float = 0.5, limit: int | None = None):
    import httpx

    dataset_payload = json.loads(DATASET_JSON.read_text(encoding="utf-8"))
    claims = dataset_payload["claims"]
    if limit is not None:
        claims = claims[:limit]

    print("=" * 80)
    print(f" 📚 VeriNews Public Dataset Benchmark: {dataset_payload['dataset']} ({len(claims)} claims)")
    print(f" Source File: {DATASET_JSON}")
    print(f" Target Server: {BASE_URL}")
    print("=" * 80)

    results = []
    cache_hits = 0
    total_live_ms = 0.0
    total_cache_ms = 0.0

    with httpx.Client(timeout=90.0) as client:
        try:
            health = client.get(f"{BASE_URL}/api/v1/health", timeout=10.0)
            if health.status_code != 200:
                print(f"❌ Backend unhealthy: {health.status_code}")
                sys.exit(1)
        except Exception as e:
            print(f"❌ Connection failed: {e}")
            sys.exit(1)

        for idx, item in enumerate(claims, 1):
            cat = item["category"]
            claim = item["claim"]
            expected = item["expected"]
            fever_id = item["fever_id"]
            fever_label = item["fever_label"]
            print(f"[{idx:02d}/{len(claims):02d}] [{cat:<10}] (FEVER #{fever_id}) {claim[:58]}...")

            t0 = time.time()
            res1 = client.post(f"{BASE_URL}/api/v1/verify", json={"text": claim})
            if res1.status_code == 429:
                print("      ⏳ Rate limited (429), sleeping 35s...")
                time.sleep(35.0)
                t0 = time.time()
                res1 = client.post(f"{BASE_URL}/api/v1/verify", json={"text": claim})
            live_ms = (time.time() - t0) * 1000

            if res1.status_code != 200:
                print(f"      ❌ HTTP {res1.status_code}: {res1.text[:80]}")
                continue

            d1 = res1.json()
            verdict = d1["verdict"]
            score = d1["truth_score"]
            total_live_ms += live_ms

            t1 = time.time()
            res2 = client.post(f"{BASE_URL}/api/v1/verify", json={"text": claim}, timeout=10.0)
            cache_ms = (time.time() - t1) * 1000
            total_cache_ms += cache_ms
            cached2 = res2.json().get("cached", False) if res2.status_code == 200 else False
            if cached2:
                cache_hits += 1

            ok = verdict in expected
            icon = "✅" if (ok and verdict != "UNVERIFIED") else ("🟡" if ok else "⚠️")
            print(
                f"      {icon} Verdict: {verdict:<11} | Score: {score:3.0f}% | Live: {live_ms:5.0f}ms | Cache: {cache_ms:4.1f}ms (Cached={cached2})"
            )

            results.append(
                {
                    "num": idx,
                    "fever_id": fever_id,
                    "fever_label": fever_label,
                    "category": cat,
                    "claim": claim,
                    "verdict": verdict,
                    "expected": expected,
                    "truth_score": score,
                    "live_ms": live_ms,
                    "cache_ms": cache_ms,
                    "cached": cached2,
                    "accurate": ok,
                    "card_url": d1.get("debunk_card_url", ""),
                }
            )
            # Keep pacing safely within 30 req/min sliding window (2 calls/claim -> wait ~4.2s)
            time.sleep(4.2)

        try:
            ds_check = client.get(f"{BASE_URL}/api/v1/verify/dataset", timeout=10.0)
            if ds_check.status_code == 200:
                ds_json = ds_check.json()
                print(f"\n🗄️ Backend DB Dataset Status: {ds_json['stored_in_db']}/{ds_json['total_claims']} stored in PostgreSQL")
        except Exception as e:
            print(f"⚠️ Could not verify /verify/dataset status: {e}")

    n = len(results)
    avg_live = total_live_ms / n if n else 0.0
    avg_cache = total_cache_ms / n if n else 0.0
    report = enrich_report_payload(
        {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "dataset": dataset_payload["dataset"],
            "total": n,
            "avg_live_ms": avg_live,
            "avg_cache_ms": avg_cache,
            "results": results,
        },
        abstention_penalty=abstention_penalty,
    )
    metrics = compute_verification_metrics(results, abstention_penalty=abstention_penalty)
    print_metrics_summary(
        title=f"📚 FEVER 50-CLAIM DATASET SUMMARY ({n} CLAIMS)",
        metrics=metrics,
        avg_live_ms=avg_live,
        avg_cache_ms=avg_cache,
        cache_hits=cache_hits,
    )

    DEFAULT_DATASET_REPORT_PATH.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"📁 Saved 50-claim dataset results to {DEFAULT_DATASET_REPORT_PATH}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="VeriNews 50-claim FEVER dataset benchmark")
    parser.add_argument(
        "--from-json",
        action="store_true",
        help="Recompute metrics from scripts/benchmark_dataset_results.json without API calls",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="Persist recomputed metrics back into benchmark_dataset_results.json",
    )
    parser.add_argument(
        "--penalty",
        type=float,
        default=0.5,
        help="Abstention penalty lambda in [0.0, 1.0] applied to UNVERIFIED fallbacks",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Optional slice limit for quick testing",
    )
    args = parser.parse_args()
    if args.from_json:
        recompute_report_file(
            DEFAULT_DATASET_REPORT_PATH,
            title="📚 FEVER 50-CLAIM DATASET SUMMARY (SAVED RUN)",
            abstention_penalty=args.penalty,
            write=args.write,
        )
    else:
        run_dataset_benchmark(abstention_penalty=args.penalty, limit=args.limit)
