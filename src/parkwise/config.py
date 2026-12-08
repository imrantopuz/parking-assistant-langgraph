"""Application settings, read from environment variables or a local .env file."""
from __future__ import annotations

from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

Provider = Literal["ollama", "gemini", "openai"]
PROVIDERS: tuple[str, ...] = ("ollama", "gemini", "openai")


class Settings(BaseSettings):
    # env_parse_none_str: an empty value (CLOCK_OVERRIDE=) means "not set"
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore", env_parse_none_str="")

    # --- LLM ---------------------------------------------------------------
    llm_provider: Provider = "ollama"
    llm_temperature: float = 0.0
    llm_timeout_s: int = 180
    llm_max_tokens: int = 400
    router_mode: Literal["agent", "rules"] = "agent"  # Stage 4: tool-calling router agent, or the Stage 1 rules

    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "qwen2.5:3b"
    ollama_cpu_only: bool = True  # num_gpu=0: run the open-source model on CPU only

    gemini_model: str = "gemini-3.8-flash"
    google_api_key: SecretStr | None = Field(
        default=None, validation_alias=AliasChoices("GOOGLE_API_KEY", "GEMINI_API_KEY")
    )

    openai_model: str = "gpt-4.1-mini"
    openai_api_key: SecretStr | None = None  # env: OPENAI_API_KEY
    openai_base_url: str | None = None  # optional: any OpenAI-compatible server (Azure proxy, vLLM, ...)

    # --- Embeddings + vector store -------------------------------------------
    # 'ollama' = nomic-embed-text through Ollama (default); 'hashing' = offline lexical
    # embeddings with no model download (CI / tests).
    embeddings_provider: Literal["ollama", "hashing"] = "ollama"
    ollama_embed_model: str = "nomic-embed-text"

    vector_backend: Literal["weaviate", "memory"] = "weaviate"
    weaviate_host: str = "localhost"
    weaviate_http_port: int = 8080
    weaviate_grpc_port: int = 50051
    weaviate_embedded: bool = False  # start an embedded Weaviate binary (tests / CI without Docker)
    weaviate_embedded_dir: Path = Path(".weaviate-embedded")
    weaviate_collection: str = "ParkingDocs"
    retrieval_k: int = 4
    hybrid_alpha: float = 0.6  # Weaviate hybrid search: 1.0 = pure vector, 0.0 = pure BM25

    # --- Data ------------------------------------------------------------------
    db_path: Path = Path("data/parking.db")
    # Stage 4: LangGraph checkpoints (chat sessions and paused reservation workflows). Empty = next to db_path
    checkpoint_path: Path | None = None
    docs_dir: Path = Path("data/static")
    seed_if_missing: bool = True
    auto_ingest: bool = True

    # --- Stage 2: administrator approval (human in the loop) -------------------------
    admin_email: str = "admin@parkwise.local"
    mail_from: str = "ParkWise Assistant <assistant@parkwise.local>"
    smtp_host: str | None = None  # empty = no e-mail; requests still appear on the admin page and API
    smtp_port: int = 1025  # Mailpit
    smtp_user: str | None = None
    smtp_password: SecretStr | None = None
    smtp_starttls: bool = False
    approval_timeout_min: int = 240  # a request nobody answers is expired and the place released
    admin_llm_provider: Provider | None = None  # LLM of the admin agent; empty = same as llm_provider

    # --- Stage 3: MCP server that records approved reservations ------------------------
    mcp_url: str | None = None  # e.g. http://mcp:8100/mcp; empty = approvals are not recorded
    mcp_token: SecretStr | None = None
    mcp_timeout_s: float = 10
    record_retry_s: int = 60  # how often failed recordings are retried in the background
    record_max_attempts: int = 20

    # --- App ---------------------------------------------------------------------
    public_base_url: str = "http://localhost:8000"
    admin_token: SecretStr = SecretStr("change-me")
    # Fixed "now" for reproducible demos and evaluation (ISO format). Empty = real time.
    clock_override: datetime | None = None
    log_level: str = "INFO"
    # Observability (Stage 4): "phoenix" sends OpenTelemetry traces to a self-hosted Arize Phoenix
    observability: Literal["off", "phoenix"] = "off"
    phoenix_collector_endpoint: str = "http://localhost:6006"
    phoenix_project: str = "parkwise"
    phoenix_api_key: str = ""  # only when Phoenix runs with authentication (PHOENIX_ENABLE_AUTH=true)
    observability_pii_mask: bool = True  # mask names, phones, plates ... in traces with the PII detector

    @property
    def checkpoint_file(self) -> Path:
        return self.checkpoint_path or self.db_path.with_name("checkpoints.sqlite")


@lru_cache
def get_settings() -> Settings:
    return Settings()
