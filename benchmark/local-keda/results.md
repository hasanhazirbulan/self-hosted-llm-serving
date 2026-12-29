# Local Kubernetes autoscaling results

On 2026-12-29 UTC, a local one-node K3s cluster on an Apple M1 Pro scaled the queue fixture from **one replica to two** and then back to **one**. The load Job completed **697 HTTP requests** with zero client errors.

The run used K3s v1.35.0+k3s1, KEDA 2.17.2, and Prometheus 3.5.0 from kube-prometheus-stack 75.15.1. The project’s chart supplied the ScaledObject and ServiceMonitor. The HPA used a Prometheus external metric with a target of four waiting requests per replica, a replica range of one to two, and a 300-second scale-down stabilization window.

The in-cluster load client ran 24 closed-loop workers for 100 seconds. Each fixture pod served two work items at a time with a 500 ms service time. The CPU fixture exposed its waiting count as `vllm:num_requests_waiting`. This run measured the Kubernetes scaling path. [The separate inference benchmark](../apple-silicon-results.md) reports vLLM Metal p95 latency.

| Observation | Time after Job submission | Sampled queue sum | HPA desired | Available replicas |
| --- | ---: | ---: | ---: | ---: |
| Idle baseline | 0.0 s | 0 | 1 | 1 |
| Queue above target | 6.3 s | 22 | 1 | 1 |
| Second replica available | 21.6 s | 22 | 2 | 2 |
| Queue drained | 111.0 s | 0 | 2 | 2 |
| Returned to one replica | 396.9 s | 0 | 1 | 1 |

The peak sampled queue sum was **26**. The observer polled approximately every three seconds while Prometheus scraped each pod every ten seconds. Replica transition times are the first observations of each state. The summed gauge uses the most recent scrape for each pod. An app update caused a 59-second pause in sampling after the queue drained.

Kubernetes recorded a `SuccessfulRescale` event for the external Prometheus metric above target and a later `SuccessfulRescale` event back to one replica.

[Reproduce the test](README.md) · [Download the observation trace](autoscaling-trace.csv)
