import argparse
import math
import os
import statistics
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from itertools import count
from pathlib import Path
from time import perf_counter

import httpx

PROMPT = (
    "Explain how continuous batching improves throughput for a language model serving API. "
    "Cover how new requests join active generation, why output lengths matter, and one latency tradeoff. "
    "Use complete sentences and aim for at least 150 words."
)


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def attempt(client, args, index):
    started = perf_counter()
    try:
        response = client.post(
            "/v1/chat/completions",
            json={
                "model": args.model, "messages": [
                    {"role": "user", "content": f"Benchmark request {index}. {PROMPT}"},
                ],
                "temperature": 0, "max_tokens": args.max_tokens,
            },
        )
        response.raise_for_status()
        payload = response.json()
        usage = payload["usage"]
        if not payload["choices"] or any(
            type(usage[field]) is not int or usage[field] < 0
            for field in ("prompt_tokens", "completion_tokens")
        ):
            return "invalid response", 0.0, 0, 0
        return "200", perf_counter() - started, usage["prompt_tokens"], usage["completion_tokens"]
    except httpx.HTTPStatusError as exc:
        return str(exc.response.status_code), 0.0, 0, 0
    except (httpx.RequestError, ValueError, KeyError, TypeError) as exc:
        return type(exc).__name__, 0.0, 0, 0


def sustained_attempts(pool, client, args, concurrency, deadline):
    indices = count()

    def worker(_):
        responses = []
        while perf_counter() < deadline:
            responses.append(attempt(client, args, f"{concurrency}-measure-{next(indices)}"))
        return responses

    return [
        response
        for worker_results in pool.map(worker, range(concurrency))
        for response in worker_results
    ]


def stage(client, args, concurrency):
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        warmup = list(pool.map(
            lambda i: attempt(client, args, f"{concurrency}-warmup-{i}"), range(args.warmup),
        ))
        failures = Counter(row[0] for row in warmup if row[0] != "200")
        if failures:
            raise RuntimeError(f"Warm-up failed at concurrency {concurrency}: {dict(failures)}")
        start_utc = datetime.now(timezone.utc)
        started = perf_counter()
        if args.duration:
            responses = sustained_attempts(pool, client, args, concurrency, started + args.duration)
        else:
            responses = list(pool.map(
                lambda i: attempt(client, args, f"{concurrency}-measure-{i}"), range(args.requests),
            ))
        elapsed = perf_counter() - started
        end_utc = datetime.now(timezone.utc)

    successful = [row for row in responses if row[0] == "200"]
    durations = sorted(row[1] * 1000 for row in successful)
    successes = len(durations)
    failures = Counter(row[0] for row in responses if row[0] != "200")
    p50 = f"{statistics.median(durations):.2f}" if successes else "—"
    p95 = f"{durations[math.ceil(.95 * successes) - 1]:.2f}" if successes else "—"
    error_summary = ", ".join(f"{kind} × {count}" for kind, count in sorted(failures.items())) or "—"
    input_tps = sum(row[2] for row in successful) / elapsed
    output_tps = sum(row[3] for row in successful) / elapsed
    row = (
        f"| {concurrency} | {len(responses)} | {successes} | {elapsed:.2f} | {p50} | {p95} | "
        f"{successes / elapsed:.2f} | {input_tps:.2f} | {output_tps:.2f} | {error_summary} |"
    )
    return row, bool(failures), start_utc, end_utc


def main():
    parser = argparse.ArgumentParser(description="Measure non-streaming chat latency through the gateway.")
    parser.add_argument("--url", default="http://127.0.0.1:8080")
    parser.add_argument("--model", default="qwen2.5-0.5b")
    parser.add_argument("--concurrency", type=positive_int, nargs="+", default=[1, 4, 16])
    workload = parser.add_mutually_exclusive_group()
    workload.add_argument("--requests", type=positive_int, help="Measured calls per concurrency (default 100)")
    workload.add_argument("--duration", type=positive_int, help="Seconds to send measured calls at each concurrency")
    parser.add_argument("--warmup", type=positive_int, default=20, help="Warm-up calls per concurrency")
    parser.add_argument("--max-tokens", type=positive_int, default=128)
    parser.add_argument("--timeout", type=positive_int, default=300)
    parser.add_argument("--environment", required=True, help="Backend, hardware, replicas, and client path")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    api_key = os.getenv("LLM_API_KEY")
    if not api_key:
        parser.error("Set LLM_API_KEY to the benchmark team's API key")
    if args.duration is None:
        args.requests = args.requests or 100
        if max(args.concurrency) > args.requests:
            parser.error("Concurrency must fit within the request count")
    if args.max_tokens > 1024:
        parser.error("Max tokens must be <= 1024")

    rows = []
    windows = []
    failed = False
    note = ""
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with httpx.Client(
        base_url=args.url, timeout=args.timeout, trust_env=False,
        headers={"Authorization": f"Bearer {api_key}"},
        limits=httpx.Limits(max_connections=max(args.concurrency), max_keepalive_connections=max(args.concurrency)),
    ) as client:
        for concurrency in args.concurrency:
            try:
                row, errors, start, end = stage(client, args, concurrency)
            except RuntimeError as exc:
                note = f"\n{exc}. Remaining stages skipped.\n"
                failed = True
                break
            print(row, flush=True)
            rows.append(row)
            windows.append(f"| {concurrency} | {start.isoformat()} | {end.isoformat()} |")
            failed |= errors

    window_table = "\n".join(windows)
    workload_description = (
        f"{args.duration} seconds of request starts per stage, followed by in-flight responses"
        if args.duration else f"{args.requests} measured requests per stage"
    )
    args.output.write_text(
        f"# Chat completion load test\n\n"
        f"- Run at {stamp}\n"
        f"- Environment — {args.environment}\n"
        f"- Served model name — `{args.model}`\n"
        f"- {workload_description}\n"
        f"- {args.warmup} warm-up requests per stage, excluded from measurements\n"
        f"- Up to {args.max_tokens} output tokens per request, temperature 0\n\n"
        "Closed-loop load through the gateway. Measured latency runs from sending the request "
        "through receiving and parsing the full response. Percentiles use successful responses "
        "and p95 uses the nearest rank. Throughput covers the full measured stage.\n\n"
        "| Concurrency | Sent | Succeeded | Seconds | p50 (ms) | p95 (ms) | Success/s | Input tok/s | Output tok/s | Errors |\n"
        "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |\n"
        + "\n".join(rows) + "\n" + note
        + "\n## Measurement windows\n\n"
        + "| Concurrency | Start (UTC) | End (UTC) |\n| ---: | :--- | :--- |\n" + window_table + "\n",
        encoding="utf-8",
    )
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
