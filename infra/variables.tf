variable "kubeconfig" {
  description = "Path to the existing cluster's kubeconfig."
  type        = string
  default     = "~/.kube/config"
}

variable "kube_context" {
  description = "Explicit context for the target GPU-enabled cluster."
  type        = string
}

variable "namespace" {
  description = "Existing namespace containing the llm-team-keys secret."
  type        = string
  default     = "llm-platform"
}

variable "gateway_image" {
  description = "Registry image reference for the Python gateway. Use an immutable tag or digest."
  type        = string
}

variable "platform_values_file" {
  description = "Optional path to Helm overrides for GPU scheduling, model, storage, or prices."
  type        = string
  default     = null
}
