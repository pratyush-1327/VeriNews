#!/usr/bin/env python3
"""
VeriNews Out-of-Distribution (OOD) Generalization Benchmark
Tests 15 unseen claims (3 per verdict class) not present in BENCHMARK_CLAIMS,
specifically testing UNATTRIBUTED satire headlines (no outlet name or domain URL),
strict out-of-context misleading twists, recent factual events, and local rumors.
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

BASE_URL = os.environ.get("BASE_URL", "http://localhost:8000")
DEFAULT_OOD_REPORT_PATH = Path(__file__).resolve().parent / "benchmark_ood_results.json"

OOD_CLAIMS = [
    # --- 1. TRUE CLAIMS (Recent verified historical/public milestones) ---
    {
        "category": "TRUE",
        "claim": "The Indian cricket team won the ICC Men's T20 World Cup in June 2024 defeating South Africa.",
        "expected": ["TRUE"],
    },
    {
        "category": "TRUE",
        "claim": "India hosted the 18th G20 Heads of State and Government Summit in New Delhi in September 2023.",
        "expected": ["TRUE"],
    },
    {
        "category": "TRUE",
        "claim": "India's Unified Payments Interface (UPI) was officially launched at the Eiffel Tower in Paris in February 2024.",
        "expected": ["TRUE"],
    },
    # --- 2. FAKE CLAIMS (Unseen scams & fabricated directives) ---
    {
        "category": "FAKE",
        "claim": "Apple announced that iOS 18 allows charging iPhones wirelessly inside a kitchen microwave in 45 seconds.",
        "expected": ["FAKE", "MISLEADING"],
    },
    {
        "category": "FAKE",
        "claim": "WhatsApp will start charging users 5 dollars per month tomorrow unless they forward this alert to 10 contacts.",
        "expected": ["FAKE", "MISLEADING"],
    },
    {
        "category": "FAKE",
        "claim": "WHO guidelines confirm drinking diluted household bleach safely prevents seasonal influenza infections.",
        "expected": ["FAKE", "MISLEADING"],
    },
    # --- 3. MISLEADING CLAIMS (Real base fact + false/distorted extrapolation or out-of-context clip) ---
    {
        "category": "MISLEADING",
        "claim": "ISRO Chandrayaan-3 rover detected sulfur on the Moon, proving ancient extraterrestrial miners visited the south pole.",
        "expected": ["MISLEADING", "FAKE"],
    },
    {
        "category": "MISLEADING",
        "claim": "Dramatic 2011 Japan earthquake video resurfaces claiming buildings collapsed in Delhi NCR this morning.",
        "expected": ["MISLEADING", "FAKE"],
    },
    {
        "category": "MISLEADING",
        "claim": "Harvard study proves eating five raw garlic cloves daily replaces all insulin therapy for diabetes within a week.",
        "expected": ["MISLEADING", "FAKE"],
    },
    # --- 4. UNATTRIBUTED SATIRE CLAIMS (No domain URL and no named satire publication) ---
    {
        "category": "SATIRE",
        "claim": "Local software engineer completes exhausting four-hour morning productivity routine at noon before opening a single work email.",
        "expected": ["SATIRE"],
    },
    {
        "category": "SATIRE",
        "claim": "Startup launches revolutionary blockchain and generative AI powered smart toaster that reliably burns bread on both sides.",
        "expected": ["SATIRE"],
    },
    {
        "category": "SATIRE",
        "claim": "New campus study confirms 95 percent of college students unlock superhuman typing speeds exclusively three hours before thesis deadline.",
        "expected": ["SATIRE"],
    },
    # --- 5. UNVERIFIED CLAIMS (Unrecorded hyper-local events) ---
    {
        "category": "UNVERIFIED",
        "claim": "Resident Welfare Committee in Block C Indiranagar prohibited green scooters from basement gate 2 starting yesterday evening.",
        "expected": ["UNVERIFIED"],
    },
    {
        "category": "UNVERIFIED",
        "claim": "A stray tabby cat wearing a yellow ribbon sat beside ticket counter 3 at Dadar railway station this morning.",
        "expected": ["UNVERIFIED"],
    },
    {
        "category": "UNVERIFIED",
        "claim": "A corner tea vendor near Civil Lines Jaipur offered free samosas to everyone wearing blue shirts last Thursday afternoon.",
        "expected": ["UNVERIFIED"],
    },
]


def run_ood_benchmark(abstention_penalty: float = 0.5):
    import httpx

    print("=" * 80)
    print(" 🧪 VeriNews 15-Claim Out-of-Distribution (OOD) Generalization Benchmark")
    print(f" Target Server: {BASE_URL}")
    print("=" * 80)

    with httpx.Client(timeout=45.0) as client:
        try:
            health = client.get(f"{BASE_URL}/api/v1/health", timeout=10.0)
            if health.status_code != 200:
                print(f"❌ Backend unhealthy: {health.status_code}")
                sys.exit(1)
        except Exception as e:
            print(f"❌ Connection failed: {e}")
            sys.exit(1)

        results = []
        cache_hits = 0
        total_live_ms = 0.0
        total_cache_ms = 0.0

        for idx, item in enumerate(OOD_CLAIMS, 1):
            cat = item["category"]
            claim = item["claim"]
            expected = item["expected"]
            print(f"[{idx:02d}/15] [{cat:<10}] {claim[:62]}...")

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
            time.sleep(3.5)

    n = len(results)
    avg_live = total_live_ms / n if n else 0.0
    avg_cache = total_cache_ms / n if n else 0.0
    report = enrich_report_payload(
        {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "total": n,
            "avg_live_ms": avg_live,
            "avg_cache_ms": avg_cache,
            "results": results,
        },
        abstention_penalty=abstention_penalty,
    )
    metrics = compute_verification_metrics(results, abstention_penalty=abstention_penalty)
    print_metrics_summary(
        title="🧪 OUT-OF-DISTRIBUTION (OOD) GENERALIZATION SUMMARY (15-CLAIM)",
        metrics=metrics,
        avg_live_ms=avg_live,
        avg_cache_ms=avg_cache,
        cache_hits=cache_hits,
    )

    DEFAULT_OOD_REPORT_PATH.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"📁 Saved OOD results to {DEFAULT_OOD_REPORT_PATH}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="VeriNews 15-claim OOD benchmark")
    parser.add_argument(
        "--from-json",
        action="store_true",
        help="Recompute UNVERIFIED-penalized metrics from existing benchmark_ood_results.json without API calls",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="Persist recomputed metrics back into benchmark_ood_results.json when using --from-json",
    )
    parser.add_argument(
        "--penalty",
        type=float,
        default=0.5,
        help="Abstention penalty lambda in [0.0, 1.0] applied to UNVERIFIED fallbacks (default: 0.5)",
    )
    args = parser.parse_args()
    if args.from_json:
        recompute_report_file(
            DEFAULT_OOD_REPORT_PATH,
            title="🧪 OUT-OF-DISTRIBUTION (OOD) SUMMARY (SAVED RUN)",
            abstention_penalty=args.penalty,
            write=args.write,
        )
    else:
        run_ood_benchmark(abstention_penalty=args.penalty)
