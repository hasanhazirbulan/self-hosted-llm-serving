# Chat completion load test

- Run at 2026-12-26T13:00:12+00:00
- Environment — Apple M1 Pro, 16 GiB unified memory, macOS 27.0.1. One vLLM 0.35.0 model server with vLLM Metal 0.35.0, Qwen2.5-0.5B-Instruct revision 7ae557604adf67be50417f59c2c2f167def9a775 in FP16, max 16 sequences. One local gateway and Redis 7.4.7 over loopback.
- Served model name — `qwen2.5-0.5b`
- 16 warm-up requests per stage, excluded from measurements
- Up to 64 output tokens per request, temperature 0

Closed-loop load through the gateway. Measured latency runs from sending the request through receiving and parsing the full response. Percentiles use successful responses and p95 uses the nearest rank. Throughput covers the full measured stage.

| Concurrency | Sent | Succeeded | Seconds | p50 (ms) | p95 (ms) | Success/s | Input tok/s | Output tok/s | Errors |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |
| 1 | 60 | 60 | 34.90 | 573.58 | 630.22 | 1.72 | 145.84 | 110.03 | — |
| 4 | 60 | 60 | 22.38 | 1476.17 | 1584.26 | 2.68 | 227.47 | 171.61 | — |
| 16 | 60 | 60 | 6.73 | 1679.14 | 1746.81 | 8.92 | 765.68 | 570.92 | — |

This single-replica baseline covers the native Apple Silicon setup. The Kubernetes deployment uses the CUDA vLLM container and requires a separate load run to measure cluster latency and validate queue-driven scaling.
