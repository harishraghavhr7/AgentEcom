import os
import secrets
from typing import Optional, List
from dotenv import load_dotenv
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Load .env without overriding real container/process environment variables
load_dotenv(override=False)
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

def _sanitize_env_val(val: Optional[str]) -> Optional[str]:
    if not val:
        return None
    cleaned = str(val).strip().strip("'\"")
    if not cleaned or cleaned.lower() in [
        "none", "null", "undefined", "your_api_key_here",
        "gsk_...", "aizasy...", "sk-or-v1-..."
    ]:
        return None
    return cleaned

class Settings(BaseSettings):
    PROJECT_NAME: str = "AgentEcom"
    API_V1_STR: str = "/api/v1"
    
    # Database
    DATABASE_URL: str = os.getenv("DATABASE_URL", "sqlite+aiosqlite:///./agentecom.db")
    
    # Cache Settings
    CACHE_DEFAULT_TTL_SECONDS: int = 3600  # Long TTL because invalidation is webhook-driven!
    SEARCH_CACHE_TTL_SECONDS: int = 600
    
    # Checkout Session Settings
    CHECKOUT_SESSION_TTL_MINUTES: int = 15  # Short-lived isolated sessions
    
    # Search Engine
    EMBEDDING_MODEL_NAME: str = "sentence-transformers/all-MiniLM-L6-v2"
    HYBRID_RRF_K: int = 60  # Standard Reciprocal Rank Fusion constant
    BM25_WEIGHT: float = 0.5
    DENSE_WEIGHT: float = 0.5
    
    # Sync & Workers
    ASYNC_INDEXING_WORKER: bool = True
    RUN_EMBEDDED_WORKER: bool = os.getenv("RUN_EMBEDDED_WORKER", "true").lower() in ("true", "1", "yes")
    WORKER_POLL_INTERVAL_SECONDS: float = float(os.getenv("WORKER_POLL_INTERVAL_SECONDS", "2.0"))
    RABBITMQ_URL: Optional[str] = _sanitize_env_val(os.getenv("RABBITMQ_URL"))
    JOB_QUEUE_BACKEND: str = os.getenv("JOB_QUEUE_BACKEND", "db").lower()  # 'db' | 'rabbitmq'
    RABBITMQ_PREFETCH_COUNT: int = int(os.getenv("RABBITMQ_PREFETCH_COUNT", "8"))
    RABBITMQ_MAX_RETRIES: int = int(os.getenv("RABBITMQ_MAX_RETRIES", "3"))
    RABBITMQ_RETRY_BASE_SECONDS: float = float(os.getenv("RABBITMQ_RETRY_BASE_SECONDS", "2.0"))

    # Kafka Event Streaming (Event-Driven Phase 4 — disabled by default)
    KAFKA_ENABLED: bool = os.getenv("KAFKA_ENABLED", "false").lower() in ("true", "1", "yes")
    KAFKA_BOOTSTRAP_SERVERS: Optional[str] = _sanitize_env_val(os.getenv("KAFKA_BOOTSTRAP_SERVERS"))
    KAFKA_CLIENT_ID: str = os.getenv("KAFKA_CLIENT_ID", "agentecom")
    KAFKA_EMBEDDINGS_HYDRATE: bool = os.getenv("KAFKA_EMBEDDINGS_HYDRATE", "false").lower() in ("true", "1", "yes")

    # Transactional Outbox (Event-Driven Phase 1)
    OUTBOX_MAX_ATTEMPTS: int = int(os.getenv("OUTBOX_MAX_ATTEMPTS", "5"))
    OUTBOX_BATCH_SIZE: int = int(os.getenv("OUTBOX_BATCH_SIZE", "50"))
    OUTBOX_BASE_BACKOFF_SECONDS: float = float(os.getenv("OUTBOX_BASE_BACKOFF_SECONDS", "2.0"))
    OUTBOX_POLL_INTERVAL_SECONDS: float = float(os.getenv("OUTBOX_POLL_INTERVAL_SECONDS", "1.0"))
    OUTBOX_RELAY_SINKS: str = os.getenv("OUTBOX_RELAY_SINKS", "local")
    OUTBOX_RETENTION_DAYS: int = int(os.getenv("OUTBOX_RETENTION_DAYS", "7"))
    PROCESSED_EVENTS_RETENTION_DAYS: int = int(os.getenv("PROCESSED_EVENTS_RETENTION_DAYS", "30"))
    HOUSEKEEPING_INTERVAL_SECONDS: int = int(os.getenv("HOUSEKEEPING_INTERVAL_SECONDS", "86400"))
    OUTBOX_STALE_PROCESSING_SECONDS: int = int(os.getenv("OUTBOX_STALE_PROCESSING_SECONDS", "300"))

    # Legacy Polling Table Retirement & Cutover Flags (Phase 5)
    LEGACY_POLLING_ENABLED: bool = os.getenv("LEGACY_POLLING_ENABLED", "true").lower() in ("true", "1", "yes")
    RETIRE_LEGACY_POLLING_TABLES: bool = os.getenv("RETIRE_LEGACY_POLLING_TABLES", "false").lower() in ("true", "1", "yes")
    REDIS_REQUIRED_FOR_READY: bool = os.getenv("REDIS_REQUIRED_FOR_READY", "true").lower() in ("true", "1", "yes")

    # Database Pooling & Migration
    DB_POOL_SIZE: int = int(os.getenv("DB_POOL_SIZE", "10"))
    DB_MAX_OVERFLOW: int = int(os.getenv("DB_MAX_OVERFLOW", "20"))
    DB_POOL_RECYCLE_SECONDS: int = int(os.getenv("DB_POOL_RECYCLE_SECONDS", "1800"))
    AUTO_INIT_DB: bool = os.getenv("AUTO_INIT_DB", "true").lower() in ("true", "1", "yes")
    AUTO_SEED_DB: bool = os.getenv("AUTO_SEED_DB", "true").lower() in ("true", "1", "yes")

    # Resilience, Limits & Observability (P3)
    RATE_LIMIT_ENABLED: bool = os.getenv("RATE_LIMIT_ENABLED", "true").lower() in ("true", "1", "yes")
    RATE_LIMIT_REQUESTS_PER_MINUTE: int = int(os.getenv("RATE_LIMIT_REQUESTS_PER_MINUTE", "120"))
    REQUEST_TIMEOUT_SECONDS: float = float(os.getenv("REQUEST_TIMEOUT_SECONDS", "60.0"))
    MAX_REQUEST_BODY_BYTES: int = int(os.getenv("MAX_REQUEST_BODY_BYTES", str(1024 * 1024)))  # 1 MiB
    CIRCUIT_BREAKER_FAILURE_THRESHOLD: int = int(os.getenv("CIRCUIT_BREAKER_FAILURE_THRESHOLD", "5"))
    CIRCUIT_BREAKER_RECOVERY_SECONDS: float = float(os.getenv("CIRCUIT_BREAKER_RECOVERY_SECONDS", "30.0"))
    LOG_FORMAT: str = os.getenv("LOG_FORMAT", "json")
    LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO")
    SERVICE_NAME: str = os.getenv("SERVICE_NAME", "agentecom")

    # Cache & Session Bounds (P1)
    CACHE_MAX_SIZE: int = int(os.getenv("CACHE_MAX_SIZE", "5000"))
    CACHE_SHARD_COUNT: int = int(os.getenv("CACHE_SHARD_COUNT", "16"))
    MAX_AGENT_SESSIONS: int = int(os.getenv("MAX_AGENT_SESSIONS", "1000"))
    SESSION_TTL_SECONDS: int = int(os.getenv("SESSION_TTL_SECONDS", str(6 * 3600)))
    MAX_SESSION_MESSAGES: int = int(os.getenv("MAX_SESSION_MESSAGES", "40"))
    MAX_LLM_CONTEXT_MESSAGES: int = int(os.getenv("MAX_LLM_CONTEXT_MESSAGES", "12"))
    REDIS_URL: Optional[str] = _sanitize_env_val(os.getenv("REDIS_URL"))
    CACHE_BACKEND: str = os.getenv("CACHE_BACKEND", "memory").lower()          # 'memory' | 'redis'
    SESSION_BACKEND: str = os.getenv("SESSION_BACKEND", "memory_db").lower()   # 'memory_db' | 'redis'
    SSE_BACKEND: str = os.getenv("SSE_BACKEND", "memory_db").lower()           # 'memory_db' | 'redis'
    RATE_LIMIT_BACKEND: str = os.getenv("RATE_LIMIT_BACKEND", "memory").lower()  # 'memory' | 'redis'
    IDEMPOTENCY_REDIS_TTL_SECONDS: int = int(os.getenv("IDEMPOTENCY_REDIS_TTL_SECONDS", "900"))
    OLLAMA_CACHE_TTL_SECONDS: int = int(os.getenv("OLLAMA_CACHE_TTL_SECONDS", "30"))
    ANN_INDEX_THRESHOLD: int = int(os.getenv("ANN_INDEX_THRESHOLD", "1000"))

    # LLM Providers Configuration (Groq, Gemini, OpenRouter, Local Ollama & Fallback Cascade)
    GROQ_API_KEY: Optional[str] = _sanitize_env_val(os.getenv("GROQ_API_KEY"))
    GROQ_MODEL_NAME: str = os.getenv("GROQ_MODEL_NAME", "llama-3.3-70b-versatile")

    GEMINI_API_KEY: Optional[str] = _sanitize_env_val(os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY"))
    GEMINI_MODEL_NAME: str = os.getenv("GEMINI_MODEL_NAME", "gemini-1.5-flash")

    OPENROUTER_API_KEY: Optional[str] = _sanitize_env_val(os.getenv("OPENROUTER_API_KEY"))
    OPENROUTER_MODEL_NAME: str = os.getenv("OPENROUTER_MODEL_NAME", "meta-llama/llama-3.3-70b-instruct")
    OPENROUTER_BASE_URL: str = os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")

    OLLAMA_BASE_URL: str = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")
    OLLAMA_MODEL_NAME: str = os.getenv("OLLAMA_MODEL_NAME", "llama3.2")
    DEFAULT_LLM_PROVIDER: str = os.getenv("DEFAULT_LLM_PROVIDER", "groq")
    FALLBACK_CASCADE_ORDER: str = os.getenv("FALLBACK_CASCADE_ORDER", "groq,gemini,openrouter")

    # LangSmith Observability & Tracing
    LANGSMITH_TRACING: bool = os.getenv("LANGSMITH_TRACING", "false").lower() in ["true", "1", "yes"]
    LANGSMITH_API_KEY: Optional[str] = os.getenv("LANGSMITH_API_KEY")
    LANGSMITH_PROJECT: str = os.getenv("LANGSMITH_PROJECT", "AgentEcom")
    LANGSMITH_ENDPOINT: str = os.getenv("LANGSMITH_ENDPOINT", "https://api.smith.langchain.com")

    # Shopify App Integration Configuration
    SHOPIFY_API_KEY: Optional[str] = _sanitize_env_val(os.getenv("SHOPIFY_API_KEY"))
    SHOPIFY_API_SECRET: Optional[str] = _sanitize_env_val(os.getenv("SHOPIFY_API_SECRET"))
    SHOPIFY_STORE_DOMAIN: Optional[str] = _sanitize_env_val(os.getenv("SHOPIFY_STORE_DOMAIN"))
    SHOPIFY_ACCESS_TOKEN: Optional[str] = _sanitize_env_val(os.getenv("SHOPIFY_ACCESS_TOKEN"))
    SHOPIFY_API_VERSION: str = os.getenv("SHOPIFY_API_VERSION", "2024-10")
    SHOPIFY_APP_URL: Optional[str] = os.getenv("SHOPIFY_APP_URL", "http://localhost:8000")

    # Security, Authentication, RBAC & CORS Configuration
    ENVIRONMENT: str = os.getenv("ENVIRONMENT", "development").lower()
    REQUIRE_AUTH_SECRETS: bool = os.getenv(
        "REQUIRE_AUTH_SECRETS",
        "true" if os.getenv("ENVIRONMENT", "development").lower() in ("production", "prod") else "false",
    ).lower() in ("true", "1", "yes")
    AUTH_SECRET_KEY: Optional[str] = _sanitize_env_val(os.getenv("AUTH_SECRET_KEY"))
    MERCHANT_API_KEY: Optional[str] = _sanitize_env_val(os.getenv("MERCHANT_API_KEY"))
    WEBHOOK_SECRET: Optional[str] = _sanitize_env_val(os.getenv("WEBHOOK_SECRET"))
    MCP_API_KEY: Optional[str] = _sanitize_env_val(os.getenv("MCP_API_KEY"))
    AUTH_TOKEN_TTL_SECONDS: int = int(os.getenv("AUTH_TOKEN_TTL_SECONDS", "3600"))
    CORS_ALLOW_ORIGINS: str = os.getenv(
        "CORS_ALLOW_ORIGINS",
        "http://localhost:8000,http://127.0.0.1:8000,http://localhost:3000,http://127.0.0.1:3000"
    )

    @property
    def cors_allow_origins_list(self) -> List[str]:
        """Parse explicit CORS allowlist; wildcard '*' is rejected when credentials are enabled."""
        origins = [
            o.strip().rstrip("/")
            for o in (self.CORS_ALLOW_ORIGINS or "").split(",")
            if o.strip() and o.strip() != "*"
        ]
        return origins

    @field_validator(
        "GROQ_API_KEY",
        "GEMINI_API_KEY",
        "OPENROUTER_API_KEY",
        "LANGSMITH_API_KEY",
        "SHOPIFY_API_SECRET",
        "AUTH_SECRET_KEY",
        "MERCHANT_API_KEY",
        "WEBHOOK_SECRET",
        "MCP_API_KEY",
        mode="before",
    )
    @classmethod
    def sanitize_keys(cls, v: Optional[str]) -> Optional[str]:
        return _sanitize_env_val(v)

    model_config = SettingsConfigDict(case_sensitive=True, env_file=".env", extra="allow")

def reload_settings() -> Settings:
    """Return active Settings without dynamically re-reading .env during request handling."""
    return settings

settings = Settings()

# Ensure LLM provider keys and fallback config are available in os.environ
if settings.GROQ_API_KEY:
    os.environ["GROQ_API_KEY"] = settings.GROQ_API_KEY
if settings.GEMINI_API_KEY:
    os.environ["GEMINI_API_KEY"] = settings.GEMINI_API_KEY
if settings.OPENROUTER_API_KEY:
    os.environ["OPENROUTER_API_KEY"] = settings.OPENROUTER_API_KEY
if settings.FALLBACK_CASCADE_ORDER:
    os.environ["FALLBACK_CASCADE_ORDER"] = settings.FALLBACK_CASCADE_ORDER

# Ensure LangSmith environment variables are set for LangChain/LangGraph automatic tracing
if settings.LANGSMITH_TRACING and settings.LANGSMITH_API_KEY:
    os.environ["LANGSMITH_TRACING"] = "true"
    os.environ["LANGCHAIN_TRACING_V2"] = "true"
    os.environ["LANGSMITH_API_KEY"] = settings.LANGSMITH_API_KEY
    os.environ["LANGCHAIN_API_KEY"] = settings.LANGSMITH_API_KEY
    os.environ["LANGSMITH_PROJECT"] = settings.LANGSMITH_PROJECT
    os.environ["LANGCHAIN_PROJECT"] = settings.LANGSMITH_PROJECT
    os.environ["LANGSMITH_ENDPOINT"] = settings.LANGSMITH_ENDPOINT
else:
    os.environ["LANGSMITH_TRACING"] = "false"
    os.environ["LANGCHAIN_TRACING_V2"] = "false"
    for k in ["LANGSMITH_API_KEY", "LANGCHAIN_API_KEY"]:
        os.environ.pop(k, None)
