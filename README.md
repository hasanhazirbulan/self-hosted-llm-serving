# Self-Hosted LLM Serving Platform

**Serve an open-weight model behind a team-aware API and scale GPU replicas as requests queue.**

The platform serves Qwen2.5-0.5B-Instruct through a FastAPI gateway with an OpenAI-compatible text chat endpoint. Redis enforces per-team request limits and token budgets across gateway replicas. Prometheus measures the vLLM scheduler queue, KEDA uses it to drive the Kubernetes HPA, and Grafana shows each team's throughput, p95 latency, and estimated token cost.

[Demo](#local-autoscaling-demo) · [Architecture](#architecture) · [Run locally](#1-run-the-containers) · [Deploy to Kubernetes](#2-deploy-to-kubernetes) · [Open Grafana](#4-open-grafana) · [Reproduce the benchmark](#5-run-and-publish-the-load-test)

## Local autoscaling demo

Under sustained load on a local K3s cluster, KEDA scaled the CPU queue fixture from **1 → 2 → 1 replicas**. The second replica was available **21.6 seconds** after Job submission. The Job completed **697 requests with zero errors**, and the deployment returned to one replica at **396.9 seconds**.

![Animated trace of the recorded Kubernetes run showing queue depth rise and available replicas change from one to two and back to one](docs/media/autoscaling-demo.gif)

[Static chart](docs/media/autoscaling-summary.png) · [Test report and raw data](benchmark/local-keda/results.md) · [Reproduce the free local test](benchmark/local-keda/README.md)

## Architecture

![Platform architecture showing FastAPI routing requests to vLLM, Redis storing quotas, Prometheus feeding Grafana and KEDA, and the Kubernetes HPA scaling vLLM pods](docs/media/architecture.png)

The default deployment keeps one model replica warm and targets four waiting requests per replica. The gateway uses the model's chat tokenizer to reserve prompt and output capacity against each team's budget. Grafana estimates cost using configured token prices. [Qwen model card](https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct) · [vLLM metrics](https://docs.vllm.ai/en/v0.10.2/design/metrics.html) · [KEDA Prometheus scaler](https://keda.sh/docs/2.17/scalers/prometheus/)

## Measured inference performance

All 180 requests succeeded in a single-replica run through the gateway on an Apple M1 Pro using vLLM Metal. Each stage measured 60 non-streaming completions with up to 64 output tokens per request.

| Concurrent clients | End-to-end p95 | Generated tokens/s |
| ---: | ---: | ---: |
| 1 | 630.22 ms | 110.03 |
| 4 | 1,584.26 ms | 171.61 |
| 16 | 1,746.81 ms | 570.92 |

[Full Apple Silicon benchmark](benchmark/apple-silicon-results.md)

## 1. Run the containers

Docker Compose 2.30+ with an NVIDIA-enabled Linux Docker host runs the API, model, and Redis. The first start downloads the model weights.

```sh
umask 077
cp teams.example.json teams.json
python3 - <<'PY'
import json
import secrets
from pathlib import Path

path = Path("teams.json")
teams = json.loads(path.read_text())
for team in teams.values():
    team["keys"] = [secrets.token_urlsafe(32)]
path.write_text(json.dumps(teams, indent=2) + "\n")
PY

GATEWAY_UID="$(id -u)" GATEWAY_GID="$(id -g)" docker compose up --build -d
docker compose ps
```

```sh
export LLM_API_KEY="$(python3 -c 'import json; print(json.load(open("teams.json"))["research"]["keys"][0])')"
curl --fail-with-body http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer $LLM_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"model":"qwen2.5-0.5b","messages":[{"role":"user","content":"Explain continuous batching in one sentence."}],"max_tokens":60}'
```

The endpoint accepts text messages with `system`, `user`, or `assistant` roles. It supports non-streaming responses, `temperature`, and a maximum of 1,024 output tokens per call. The default context window is 4,096 tokens.

## 2. Deploy to Kubernetes

This deployment is optional. The repository and local benchmark require no cloud account. A hosted GPU cluster incurs provider charges.

Use an existing Kubernetes cluster with an NVIDIA device plugin, GPU worker nodes, a NetworkPolicy-capable CNI, a default dynamic storage class, and outbound access to pull images and weights. Each vLLM replica requests one GPU. Provide up to four GPUs to exercise the default scaling range. If your GPU nodes require tolerations or a node selector, set `model.tolerations` and `model.nodeSelector` in a Helm values file and pass its path as `platform_values_file`.

Build the gateway image for the worker architecture and push it to a registry the cluster can pull from. Use a new immutable tag or digest for each rollout. Generate `teams.json` as shown above.

```sh
export PLATFORM_CONTEXT='my-gpu-cluster'
export GATEWAY_IMAGE='registry.example.com/your-team/llm-gateway:0.1.0'

docker buildx build --platform linux/amd64 -f gateway/Dockerfile -t "$GATEWAY_IMAGE" --push .
kubectl --context "$PLATFORM_CONTEXT" create namespace llm-platform
kubectl --context "$PLATFORM_CONTEXT" -n llm-platform create secret generic llm-team-keys \
  --from-file=teams.json

terraform -chdir=infra init
terraform -chdir=infra plan \
  -var "kube_context=$PLATFORM_CONTEXT" -var "gateway_image=$GATEWAY_IMAGE"
terraform -chdir=infra apply \
  -var "kube_context=$PLATFORM_CONTEXT" -var "gateway_image=$GATEWAY_IMAGE"
```

Terraform installs the pinned monitoring stack and KEDA before deploying the platform chart. It uses your cluster context and leaves cluster provisioning to the cluster owner. Keep the Kubernetes context, namespace, and registry image aligned with your environment. The app ships as ClusterIP services. For external access, terminate TLS at a trusted ingress and expose only `POST /v1/chat/completions`.

KEDA reads the sum of `vllm:num_requests_waiting` across model pods. The default target is four waiting requests per replica, with a minimum of one warm replica and a five-minute scale-down stabilization window. Expect cold replica starts to include weight loading. Observe the HPA and pods during sustained load.

For a two-GPU GKE Standard benchmark, pass `-var 'platform_values_file=../deploy/gke-benchmark-values.yaml'` to both Terraform commands. The [GKE values file](deploy/gke-benchmark-values.yaml) targets NVIDIA L4 nodes and caps vLLM at two replicas. Start with both GPU nodes ready to isolate pod scaling from node provisioning. [GKE Standard GPU node pools](https://docs.cloud.google.com/kubernetes-engine/docs/how-to/gpus)

```sh
kubectl --context "$PLATFORM_CONTEXT" -n llm-platform get scaledobject,hpa,pods
kubectl --context "$PLATFORM_CONTEXT" -n llm-platform get hpa -w
kubectl --context "$PLATFORM_CONTEXT" -n llm-platform port-forward svc/llm-gateway 8080:8080
```

Port-forwarding the gateway service selects one gateway pod. Use a cluster-local benchmark client against the Service DNS name, or a trusted ingress, for a run that exercises gateway service balancing.

## 3. Configure team limits

Each team can have multiple bearer keys that share a fixed UTC-minute request limit and a UTC-day token budget. Redis atomically checks and reserves prompt tokens plus the requested maximum output. The gateway uses vLLM’s chat tokenizer and refunds unused tokens on a response with reported usage. It keeps the reservation when generation fails or usage is unavailable. A team limit returns HTTP 429 with `Retry-After`. A Redis outage fails admission closed with HTTP 503.

Rotate keys by updating the Kubernetes Secret and rolling the gateway pods. The example uses a single persistent Redis instance. Plan durable backups if quota state must survive loss of its volume. Use a consistent model/tokenizer revision across replicas. Drain traffic or use a separate deployment when changing the model revision.

## 4. Open Grafana

```sh
kubectl --context "$PLATFORM_CONTEXT" -n monitoring port-forward svc/monitoring-grafana 3000:80
```

Sign in at `http://127.0.0.1:3000` as `admin`. The release stores the password in the `monitoring-grafana` Secret. Open **Self-Hosted LLM Serving** and select a team. Panels show input/output tokens per second, histogram-based p95 for successful requests, estimated token cost over the last hour, response statuses, per-pod queue depth, and ready replicas.

Cost is reported token usage multiplied by the gateway's configured input and output prices. Helm defaults to illustrative prices of $0.10 per million input tokens and $0.30 per million output tokens. Set `gateway.inputUsdPerMillion` and `gateway.outputUsdPerMillion` to your internal rates.

## 5. Run and publish the load test

Run the client against the gateway with a dedicated team and sufficient rate and token budgets. The default workload uses a varying prompt identifier, temperature zero, and 128 maximum output tokens. Set `--environment` to the actual GPU, model revision, vLLM version, replica range, and client network path. Use a sufficiently long stage to observe scale-up, then record the ready replica counts alongside the report.

```sh
python3 -m venv .venv
.venv/bin/pip install -r gateway/requirements.txt
.venv/bin/python benchmark/load.py \
  --url http://127.0.0.1:8080 --concurrency 1 4 16 32 \
  --requests 100 --environment 'Describe the measured setup here' \
  --output benchmark/kubernetes-results.md
```

The Markdown report includes measured p50 and p95, request and token throughput, and error counts for each stage. The script exits with a failure status when a stage has errors, and the report preserves those results. Treat reports from different backends, replica settings, or network paths as separate measurements.

### Verify queue-driven scale-up

Start with one available vLLM pod and enough GPU capacity for at least one more. Run a sustained stage with concurrency above the model's configured `maxSequences`. For example, with the default 16 sequences per pod, use `--concurrency 32 --duration 300` in place of the request-count options above. Each worker sends requests until the deadline, then finishes its last in-flight request.

Use the report's UTC measurement window to inspect these three Prometheus series. Adjust the namespace if your Helm release uses a different one. Check that the queue rises, the HPA raises its desired count, and an additional model pod becomes available. An increase in desired replicas alone means the HPA asked for more capacity.

```promql
sum(vllm:num_requests_waiting{namespace="llm-platform",service="llm-vllm"})
kube_horizontalpodautoscaler_status_desired_replicas{namespace="llm-platform",horizontalpodautoscaler="keda-hpa-llm-vllm"}
kube_deployment_status_replicas_available{namespace="llm-platform",deployment="llm-vllm"}
```

Save the queue depth and replica-count timestamps with the latency report. Use `kubectl describe hpa keda-hpa-llm-vllm -n llm-platform` to check the configured scaling metric and successful rescale events. [Prometheus range queries](https://prometheus.io/docs/prometheus/latest/querying/api/#range-queries) · [HPA metrics](https://github.com/kubernetes/kube-state-metrics/blob/main/docs/metrics/workload/horizontalpodautoscaler-metrics.md)
