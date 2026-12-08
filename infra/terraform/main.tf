# ParkWise (Stage 1 + Stage 2) on the laptop's Docker engine.
# Ollama and Jenkins run natively on macOS (Ollama needs the Apple GPU / native CPU; Jenkins
# drives docker + terraform). Everything else is declared here.

locals {
  labels = {
    "project"    = "parkwise"
    "managed-by" = "terraform"
  }
}

resource "docker_network" "parkwise" {
  name = "parkwise-net"
}

resource "docker_volume" "weaviate_data" {
  name = "parkwise-weaviate-data"
}

resource "docker_volume" "app_state" {
  name = "parkwise-app-state" # SQLite: dynamic data + reservations, and the LangGraph checkpoints (Stage 4)
}

# ---------------------------------------------------------------- Weaviate
resource "docker_image" "weaviate" {
  name         = "cr.weaviate.io/semitechnologies/weaviate:${var.weaviate_version}"
  keep_locally = true
}

resource "docker_container" "weaviate" {
  name    = "parkwise-weaviate"
  image   = docker_image.weaviate.image_id
  restart = "unless-stopped"
  command = ["--host", "0.0.0.0", "--port", "8080", "--scheme", "http"]

  env = [
    "QUERY_DEFAULTS_LIMIT=25",
    "AUTHENTICATION_ANONYMOUS_ACCESS_ENABLED=true", # bound to localhost only, see ports below
    "PERSISTENCE_DATA_PATH=/var/lib/weaviate",
    "DEFAULT_VECTORIZER_MODULE=none", # vectors come from our own embedding model
    "ENABLE_MODULES=",
    "CLUSTER_HOSTNAME=node1",
  ]

  ports {
    internal = 8080
    external = var.weaviate_http_port
    ip       = "127.0.0.1"
  }
  ports {
    internal = 50051
    external = var.weaviate_grpc_port
    ip       = "127.0.0.1"
  }

  volumes {
    volume_name    = docker_volume.weaviate_data.name
    container_path = "/var/lib/weaviate"
  }

  networks_advanced {
    name    = docker_network.parkwise.name
    aliases = ["weaviate"]
  }

  dynamic "labels" {
    for_each = local.labels
    content {
      label = labels.key
      value = labels.value
    }
  }
}

# ------------------------------------------- Mailpit (Stage 2: administrator's mailbox)
# Catches every e-mail the admin agent sends; the administrator reads them at http://localhost:8025.
resource "docker_image" "mailpit" {
  name         = "axllent/mailpit:${var.mailpit_version}"
  keep_locally = true
}

resource "docker_container" "mailpit" {
  name    = "parkwise-mailpit"
  image   = docker_image.mailpit.image_id
  restart = "unless-stopped"
  env     = ["MP_MAX_MESSAGES=500"]

  ports {
    internal = 8025
    external = var.mailpit_ui_port
    ip       = "127.0.0.1"
  }

  networks_advanced {
    name    = docker_network.parkwise.name
    aliases = ["mailpit"] # SMTP on mailpit:1025, inside the Docker network only
  }

  dynamic "labels" {
    for_each = local.labels
    content {
      label = labels.key
      value = labels.value
    }
  }
}

# ------------------------------------------------ Phoenix (Stage 4: observability)
# Arize Phoenix receives OpenTelemetry traces from the API and the MCP server (OTLP over HTTP on phoenix:6006)
# and shows them at http://localhost:6006. Traces live on their own volume; personal data is removed by the
# services before export (src/parkwise/observability.py).
resource "docker_image" "phoenix" {
  name         = var.phoenix_image
  keep_locally = true
}

resource "docker_volume" "phoenix_data" {
  name = "parkwise-phoenix-data"
}

resource "docker_container" "phoenix" {
  name    = "parkwise-phoenix"
  image   = docker_image.phoenix.image_id
  restart = "unless-stopped"
  env = [
    "PHOENIX_WORKING_DIR=/mnt/data",
    "PHOENIX_PORT=6006",
    # Phoenix 21+ turns authentication on in Docker (it binds to all interfaces inside the container). The port
    # is published on 127.0.0.1 only, so it stays local; set phoenix_enable_auth=true and PHOENIX_API_KEY to lock it.
    "PHOENIX_ENABLE_AUTH=${var.phoenix_enable_auth}",
  ]

  ports {
    internal = 6006
    external = var.phoenix_port
    ip       = "127.0.0.1"
  }

  volumes {
    volume_name    = docker_volume.phoenix_data.name
    container_path = "/mnt/data"
  }

  networks_advanced {
    name    = docker_network.parkwise.name
    aliases = ["phoenix"]
  }

  dynamic "labels" {
    for_each = local.labels
    content {
      label = labels.key
      value = labels.value
    }
  }
}

# ------------------------------------------- MCP server (Stage 3: reservations file)
# Same image as the API, started with the MCP server instead. Writes /app/state/reservations.txt on its own
# volume; non-root (image user), read-only root file system, bearer token required.
resource "docker_volume" "mcp_data" {
  name = "parkwise-mcp-data"
}

resource "docker_container" "mcp" {
  name      = "parkwise-mcp"
  image     = "parkwise-api:${var.image_tag}" # same image as the API
  restart   = "unless-stopped"
  command   = ["uvicorn", "parkwise.mcp_server.app:app", "--host", "0.0.0.0", "--port", "8100", "--no-access-log"]
  read_only = true
  tmpfs     = { "/tmp" = "rw,size=16m" }
  env = [
    "MCP_TOKEN=${var.mcp_token}",
    "MCP_LEDGER_PATH=/app/state/reservations.txt",
    "MCP_ALLOWED_HOSTS=mcp:8100,localhost:${var.mcp_port},127.0.0.1:${var.mcp_port}",
    "PYTHONDONTWRITEBYTECODE=1",
    "OBSERVABILITY=${var.observability}",
    "PHOENIX_COLLECTOR_ENDPOINT=http://phoenix:6006",
    "OBSERVABILITY_PII_MASK=false", # its spans carry only the reference and the status, no personal data
  ]

  ports {
    internal = 8100
    external = var.mcp_port
    ip       = "127.0.0.1"
  }

  volumes {
    volume_name    = docker_volume.mcp_data.name
    container_path = "/app/state"
  }

  networks_advanced {
    name    = docker_network.parkwise.name
    aliases = ["mcp"]
  }

  healthcheck {
    test         = ["CMD", "python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://localhost:8100/health', timeout=4).status == 200 else 1)"]
    interval     = "15s"
    timeout      = "5s"
    start_period = "20s"
    retries      = 5
  }

  dynamic "labels" {
    for_each = local.labels
    content {
      label = labels.key
      value = labels.value
    }
  }
}

# -------------------------------------------------------------- FastAPI app
resource "docker_container" "api" {
  name    = "parkwise-api"
  image   = "parkwise-api:${var.image_tag}" # built locally by the pipeline
  restart = "unless-stopped"

  env = [
    "LLM_PROVIDER=${var.llm_provider}",
    "ROUTER_MODE=${var.router_mode}",
    "OLLAMA_BASE_URL=${var.ollama_base_url}",
    "OLLAMA_MODEL=${var.ollama_model}",
    "OLLAMA_CPU_ONLY=${var.ollama_cpu_only}",
    "GEMINI_MODEL=${var.gemini_model}",
    "GOOGLE_API_KEY=${var.google_api_key}",
    "OPENAI_MODEL=${var.openai_model}",
    "OPENAI_API_KEY=${var.openai_api_key}",
    "EMBEDDINGS_PROVIDER=${var.embeddings_provider}",
    "VECTOR_BACKEND=weaviate",
    "WEAVIATE_HOST=weaviate",
    "WEAVIATE_HTTP_PORT=8080",
    "WEAVIATE_GRPC_PORT=50051",
    "ADMIN_TOKEN=${var.admin_token}",
    "PUBLIC_BASE_URL=http://localhost:${var.api_port}",
    "AUTO_INGEST=true",
    "SMTP_HOST=mailpit",
    "SMTP_PORT=1025",
    "ADMIN_EMAIL=${var.admin_email}",
    "APPROVAL_TIMEOUT_MIN=${var.approval_timeout_min}",
    "MCP_URL=http://mcp:8100/mcp",
    "MCP_TOKEN=${var.mcp_token}",
    "OBSERVABILITY=${var.observability}",
    "PHOENIX_COLLECTOR_ENDPOINT=http://phoenix:6006",
  ]

  ports {
    internal = 8000
    external = var.api_port
    ip       = "127.0.0.1"
  }

  volumes {
    volume_name    = docker_volume.app_state.name
    container_path = "/app/state"
  }

  networks_advanced {
    name    = docker_network.parkwise.name
    aliases = ["api"]
  }

  # Ollama runs on the Mac. Rancher Desktop resolves host.docker.internal to the Mac by itself;
  # do NOT map it to "host-gateway" here: on Rancher Desktop that points to the Linux VM, not the Mac.

  dynamic "labels" {
    for_each = local.labels
    content {
      label = labels.key
      value = labels.value
    }
  }

  depends_on = [docker_container.weaviate, docker_container.mailpit, docker_container.mcp, docker_container.phoenix]
}

# ------------------------------------------------------------- Streamlit UI
resource "docker_container" "ui" {
  name    = "parkwise-ui"
  image   = "parkwise-ui:${var.image_tag}"
  restart = "unless-stopped"
  env     = ["API_URL=http://api:8000", "MAILPIT_URL=http://localhost:${var.mailpit_ui_port}"]

  ports {
    internal = 8501
    external = var.ui_port
    ip       = "127.0.0.1"
  }

  networks_advanced {
    name = docker_network.parkwise.name
  }

  dynamic "labels" {
    for_each = local.labels
    content {
      label = labels.key
      value = labels.value
    }
  }

  depends_on = [docker_container.api]
}
