terraform {
  required_version = ">= 1.6, < 2.0"

  required_providers {
    helm = {
      source  = "hashicorp/helm"
      version = "~> 2.17.0"
    }
  }
}

provider "helm" {
  kubernetes {
    config_path    = pathexpand(var.kubeconfig)
    config_context = var.kube_context
  }
}

resource "helm_release" "monitoring" {
  name             = "monitoring"
  namespace        = "monitoring"
  create_namespace = true
  repository       = "https://prometheus-community.github.io/helm-charts"
  chart            = "kube-prometheus-stack"
  version          = "75.15.1"
  atomic           = true
  timeout          = 600

  values = [yamlencode({
    alertmanager = { enabled = false }
    grafana = {
      sidecar = {
        datasources = { uid = "prometheus" }
      }
    }
    prometheus = {
      prometheusSpec = {
        retention = "7d"
        serviceMonitorNamespaceSelector = {
          matchExpressions = [{
            key      = "kubernetes.io/metadata.name"
            operator = "In"
            values   = [var.namespace, "monitoring"]
          }]
        }
      }
    }
  })]
}

resource "helm_release" "keda" {
  name             = "keda"
  namespace        = "keda"
  create_namespace = true
  repository       = "https://kedacore.github.io/charts"
  chart            = "keda"
  version          = "2.17.2"
  atomic           = true
  timeout          = 600
}

resource "helm_release" "platform" {
  name      = "llm-platform"
  namespace = var.namespace
  chart     = "${path.module}/../deploy/chart"
  atomic    = true
  timeout   = 1200

  values = concat(
    var.platform_values_file == null ? [] : [file(var.platform_values_file)],
    [yamlencode({ gateway = { image = var.gateway_image } })],
  )

  depends_on = [helm_release.monitoring, helm_release.keda]
}
