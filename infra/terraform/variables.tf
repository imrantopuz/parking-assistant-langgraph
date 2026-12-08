variable "docker_host" {
  description = "Docker daemon socket. Rancher Desktop with administrative access: unix:///var/run/docker.sock; without it: unix:///Users/<you>/.rd/docker.sock"
  type        = string
  default     = "unix:///var/run/docker.sock"
}

variable "image_tag" {
  description = "Tag of the parkwise-api and parkwise-ui images built by the CI pipeline (git short SHA)"
  type        = string
  default     = "dev"
}

variable "weaviate_version" {
  description = "Weaviate server image version"
  type        = string
  default     = "1.32.0"
}

variable "llm_provider" {
  description = "Default LLM: ollama (local CPU model), gemini or openai"
  type        = string
  default     = "ollama"
  validation {
    condition     = contains(["ollama", "gemini", "openai"], var.llm_provider)
    error_message = "llm_provider must be 'ollama', 'gemini' or 'openai'."
  }
}

variable "router_mode" {
  description = "Stage 4 router: agent (tool-calling LLM agent, rules as safety net) or rules (Stage 1 rule router only)"
  type        = string
  default     = "agent"
  validation {
    condition     = contains(["agent", "rules"], var.router_mode)
    error_message = "router_mode must be 'agent' or 'rules'."
  }
}

variable "ollama_base_url" {
  description = "Ollama runs natively on the Mac (Metal/CPU); containers reach it through host.docker.internal"
  type        = string
  default     = "http://host.docker.internal:11434"
}

variable "ollama_model" {
  type    = string
  default = "qwen2.5:3b"
}

variable "ollama_cpu_only" {
  type    = bool
  default = true
}

variable "gemini_model" {
  type    = string
  default = "gemini-3.8-flash"
}

variable "google_api_key" {
  description = "Gemini API key (pass via TF_VAR_google_api_key; never commit it)"
  type        = string
  default     = ""
  sensitive   = true
}

variable "openai_model" {
  type    = string
  default = "gpt-4.1-mini"
}

variable "openai_api_key" {
  description = "OpenAI API key (pass via TF_VAR_openai_api_key; never commit it)"
  type        = string
  default     = ""
  sensitive   = true
}

variable "admin_token" {
  description = "Token for POST /admin/ingest (pass via TF_VAR_admin_token)"
  type        = string
  default     = "change-me"
  sensitive   = true
}

variable "embeddings_provider" {
  type    = string
  default = "ollama"
}

variable "api_port" {
  type    = number
  default = 8000
}

variable "ui_port" {
  type    = number
  default = 8501
}

variable "weaviate_http_port" {
  type    = number
  default = 8080
}

variable "weaviate_grpc_port" {
  type    = number
  default = 50051
}

# ---------------------------------------------------- Stage 2: administrator approval
variable "mailpit_version" {
  description = "Mailpit image (local SMTP server that catches the administrator's e-mails)"
  type        = string
  default     = "v1.31.6"
}

variable "mailpit_ui_port" {
  description = "Mailpit web UI (the administrator's mailbox) on localhost"
  type        = number
  default     = 8025
}

variable "admin_email" {
  description = "Where approval requests are sent"
  type        = string
  default     = "admin@parkwise.local"
}

variable "approval_timeout_min" {
  description = "Minutes before an unanswered approval request expires and its place is released"
  type        = number
  default     = 240
}

# ---------------------------------------------------- Stage 3: MCP server
variable "mcp_token" {
  description = "Shared secret between the API and the MCP server (at least 16 characters)"
  type        = string
  sensitive   = true
}

variable "mcp_port" {
  description = "MCP server port on 127.0.0.1 (for the smoke test and MCP Inspector)"
  type        = number
  default     = 8100
}

# ------------------------------------------------------------ Stage 4: observability
variable "observability" {
  description = "phoenix: the API and the MCP server send traces to the Phoenix container; off: no tracing"
  type        = string
  default     = "phoenix"
  validation {
    condition     = contains(["phoenix", "off"], var.observability)
    error_message = "observability must be 'phoenix' or 'off'."
  }
}

variable "phoenix_image" {
  description = "Arize Phoenix image (pinned; tags are version-<major>.<minor>)"
  type        = string
  default     = "arizephoenix/phoenix:version-22.2"
}

variable "phoenix_enable_auth" {
  description = "Phoenix login and API keys. false: open, but published on 127.0.0.1 only. true: create a system API key in the Phoenix UI and give it to the services as PHOENIX_API_KEY"
  type        = bool
  default     = false
}

variable "phoenix_port" {
  description = "Phoenix UI and OTLP endpoint on localhost"
  type        = number
  default     = 6006
}
