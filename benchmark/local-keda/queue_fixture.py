"""Exercise the scheduler queue signal with a bounded CPU-side HTTP workload."""

import argparse
import json
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import BoundedSemaphore, Lock
from time import monotonic, sleep

slots = BoundedSemaphore(2)
queue_lock = Lock()
waiting = 0


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        global waiting
        if self.path == "/work":
            if not slots.acquire(blocking=False):
                with queue_lock:
                    waiting += 1
                slots.acquire()
                with queue_lock:
                    waiting -= 1
            try:
                sleep(0.5)
            finally:
                slots.release()
            self.reply("ok\n", "text/plain")
        elif self.path == "/metrics":
            with queue_lock:
                sample = waiting
            self.reply(
                "# TYPE vllm:num_requests_waiting gauge\n"
                f"vllm:num_requests_waiting {sample}\n",
                "text/plain; version=0.0.4",
            )
        elif self.path == "/health":
            self.reply("ok\n", "text/plain")
        else:
            self.send_error(404)

    def reply(self, body, content_type):
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *_):
        pass


class QueueServer(ThreadingHTTPServer):
    request_queue_size = 64


def load(url, duration, concurrency):
    deadline = monotonic() + duration

    def worker(_):
        counts = Counter()
        while monotonic() < deadline:
            try:
                with urllib.request.urlopen(url, timeout=45) as response:
                    response.read()
                    counts[str(response.status)] += 1
            except OSError as exc:
                counts[type(exc).__name__] += 1
        return counts

    results = Counter()
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        for counts in pool.map(worker, range(concurrency)):
            results.update(counts)
    print(json.dumps(results, sort_keys=True), flush=True)
    return int(results["200"] == 0 or sum(results.values()) != results["200"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    subcommands.add_parser("serve")
    client = subcommands.add_parser("load")
    client.add_argument("--url", default="http://llm-vllm:8000/work")
    client.add_argument("--duration", type=int, default=100)
    client.add_argument("--concurrency", type=int, default=24)
    args = parser.parse_args()
    if args.command == "serve":
        QueueServer(("", 8000), Handler).serve_forever()
    else:
        if args.duration < 1 or args.concurrency < 1:
            parser.error("Duration and concurrency must be positive")
        raise SystemExit(load(args.url, args.duration, args.concurrency))
