# Local queue-depth autoscaling test

This test uses a disposable local Kubernetes cluster and the same Prometheus Operator, KEDA, and scaler template as the GPU deployment. The Python fixture replaces vLLM solely for this trial. Each pod executes up to two concurrent work items with a 500 ms service time and counts requests waiting for a slot. It exposes that measured queue depth under the same Prometheus metric name as vLLM. An in-cluster Job sends 24 concurrent HTTP requests to the fixture Service for 100 seconds.

Use a fresh local cluster, such as k3s on Lima, and select its context explicitly. The setup below uses the platform's default namespace and release names. Run the commands from the repository root.

```sh
export LOCAL_KUBE_CONTEXT='your-local-context'

helm --kube-context "$LOCAL_KUBE_CONTEXT" upgrade --install monitoring kube-prometheus-stack \
  --repo https://prometheus-community.github.io/helm-charts --version 75.15.1 \
  -n monitoring --create-namespace --wait --timeout 8m \
  -f benchmark/local-keda/monitoring-values.yaml

helm --kube-context "$LOCAL_KUBE_CONTEXT" upgrade --install keda keda \
  --repo https://kedacore.github.io/charts --version 2.17.2 \
  -n keda --create-namespace --wait --timeout 8m

kubectl --context "$LOCAL_KUBE_CONTEXT" create namespace llm-platform
kubectl --context "$LOCAL_KUBE_CONTEXT" -n llm-platform create configmap llm-queue-fixture \
  --from-file=benchmark/local-keda/queue_fixture.py
kubectl --context "$LOCAL_KUBE_CONTEXT" -n llm-platform apply \
  -f benchmark/local-keda/fixture.yaml

helm template llm-platform deploy/chart -n llm-platform \
  --set gateway.image=unused.invalid/gateway:local --set model.maxReplicas=2 \
  --set monitoring.namespace=llm-platform \
  --show-only templates/scaler.yaml --show-only templates/observability.yaml \
  | kubectl --context "$LOCAL_KUBE_CONTEXT" -n llm-platform apply -f -

kubectl --context "$LOCAL_KUBE_CONTEXT" -n monitoring port-forward \
  svc/monitoring-kube-prometheus-prometheus 19090:9090
```

The chart render uses a placeholder gateway image because the Helm chart requires an image value. Only the scaler and observability resources are rendered. Their unused Grafana dashboard ConfigMap is placed in the test namespace so the bundle can be applied as one command. The scaler still queries Prometheus in the `monitoring` namespace. After the port-forward starts, run the observer in another terminal.

```sh
python3 benchmark/local-keda/observe.py --context "$LOCAL_KUBE_CONTEXT" \
  --output /tmp/local-keda-trace.csv
```

The observer waits for zero queued requests and one available pod, starts the load Job, and records the queue, HPA desired replica count, and available replica count until the system returns to one pod. The production five-minute downscale stabilization window remains enabled. The fixture measures queue-driven replica behavior without running the model or using cloud resources.
