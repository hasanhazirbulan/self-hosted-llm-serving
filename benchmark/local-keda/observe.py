"""Record the Prometheus queue and Kubernetes replica counts for a local KEDA trial."""

import argparse
import csv
import json
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic, sleep

FIXTURE_DIR = Path(__file__).resolve().parent
SAMPLE_INTERVAL = 3


def kubectl(args, *command):
    return subprocess.check_output(
        ["kubectl", "--context", args.context, "-n", args.namespace, "--request-timeout=10s", *command],
        text=True,
        timeout=15,
    )


def observe(args):
    query = f'sum(vllm:num_requests_waiting{{namespace="{args.namespace}",service="llm-vllm"}})'
    parameters = urllib.parse.urlencode({"query": query})
    with urllib.request.urlopen(f"{args.prometheus.rstrip('/')}/api/v1/query?{parameters}", timeout=5) as response:
        data = json.load(response)
    values = data["data"]["result"]
    if len(values) != 1:
        raise ValueError("Expected one queue metric from the fixture ServiceMonitor")
    queue_depth = int(float(values[0]["value"][1]))

    resources = json.loads(kubectl(args, "get", "deployment/llm-vllm", "hpa/keda-hpa-llm-vllm", "-o", "json"))
    by_kind = {item["kind"]: item for item in resources["items"]}
    deployment = by_kind["Deployment"]["status"]
    hpa = by_kind["HorizontalPodAutoscaler"]["status"]
    return queue_depth, hpa.get("desiredReplicas", 0), deployment.get("availableReplicas", 0)


def run(args):
    deadline = monotonic() + 90
    while True:
        try:
            if observe(args) == (0, 1, 1):
                break
        except (ValueError, urllib.error.URLError):
            pass
        if monotonic() >= deadline:
            raise RuntimeError("The one-replica idle baseline never became observable")
        sleep(SAMPLE_INTERVAL)

    start_utc = datetime.now(timezone.utc)
    started = monotonic()
    queue_exceeded_target = False
    scaled_up = False
    previous = None
    deadline = started + args.timeout
    with args.output.open("x", newline="", encoding="utf-8") as output:
        writer = csv.writer(output)
        writer.writerow(["utc", "elapsed_seconds", "queue", "hpa_desired", "available"])
        writer.writerow([start_utc.isoformat(), "0.0", 0, 1, 1])
        output.flush()
        print(kubectl(args, "create", "-f", str(FIXTURE_DIR / "load-job.yaml")).strip(), flush=True)

        while monotonic() < deadline:
            try:
                sample = observe(args)
            except (ValueError, urllib.error.URLError):
                sleep(SAMPLE_INTERVAL)
                continue
            sample_utc = datetime.now(timezone.utc)
            elapsed = monotonic() - started
            if abs((sample_utc - start_utc).total_seconds() - elapsed) > 5:
                raise RuntimeError("Host sleep or a clock change interrupted the timing; rerun the test")
            writer.writerow([sample_utc.isoformat(), f"{elapsed:.2f}", *sample])
            output.flush()
            queue, desired, available = sample
            if sample != previous:
                print(f"{elapsed:.1f}s: queue={queue} desired={desired} available={available}", flush=True)
                previous = sample
            queue_exceeded_target |= queue > 4
            scaled_up |= queue_exceeded_target and desired == 2 and available == 2
            if scaled_up and sample == (0, 1, 1):
                kubectl(args, "wait", "--for=condition=complete", "job/llm-queue-load", "--timeout=2s")
                print(kubectl(args, "logs", "job/llm-queue-load").strip(), flush=True)
                return
            sleep(SAMPLE_INTERVAL)
    raise RuntimeError("Timed out without observing queue, scale-up to two, and return to one")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context", required=True)
    parser.add_argument("--namespace", default="llm-platform")
    parser.add_argument("--prometheus", default="http://127.0.0.1:19090")
    parser.add_argument("--timeout", type=int, default=540)
    parser.add_argument("--output", type=Path, required=True)
    run(parser.parse_args())


if __name__ == "__main__":
    main()
