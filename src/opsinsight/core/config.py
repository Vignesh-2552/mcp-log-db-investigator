import logging
import os
from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Every Datadog site; the API host is always `api.<site>`. A fixed list because
# both keys are sent to that host: a typo in DD_SITE must not send them elsewhere.
DATADOG_SITES = (
    "datadoghq.com",
    "us3.datadoghq.com",
    "us5.datadoghq.com",
    "datadoghq.eu",
    "ap1.datadoghq.com",
    "ap2.datadoghq.com",
    "uk1.datadoghq.com",
    "ddog-gov.com",
    "us2.ddog-gov.com",
)

_LEGACY_AWS_ENV_VARS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_REGION")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Database
    # SecretStr: the DSN usually embeds the DB password, so keep it out of
    # repr()/validation errors/logs. Read it via `db_dsn`.
    db_url: SecretStr = SecretStr("postgresql+asyncpg://localhost:5432/appdb")
    db_max_rows: int = Field(500, ge=1)
    db_statement_timeout_ms: int = Field(15000, ge=1)
    db_idle_txn_timeout_ms: int = Field(30000, ge=1)
    db_max_cell_bytes: int = Field(4096, ge=64)
    # Cap on the serialized size of the rows one DB tool call returns; rows
    # past it are dropped and the response is marked truncated. Row/cell caps
    # alone still allow ~100 MB (500 rows x many wide columns).
    db_max_response_bytes: int = Field(1_000_000, ge=1)
    # DB tool calls running at once (per server process). Further calls wait
    # up to db_queue_timeout_s, then fail with `server_busy` instead of piling
    # onto the connection pool.
    db_max_concurrent_queries: int = Field(4, ge=1)
    db_queue_timeout_s: float = Field(5.0, gt=0)
    db_schema_cache_ttl_s: int = Field(600, ge=0)
    db_store_identifier_columns: str = "domain,domain_name,hostname,host,store_name,slug,subdomain"
    db_historical_schema_prefixes: str = "migration"

    # AWS / CloudWatch
    aws_profile: str | None = None
    cloudwatch_access_key_id: str | None = None
    cloudwatch_secret_access_key: SecretStr | None = None
    cloudwatch_region: str | None = None
    cloudwatch_allowed_log_group: str | None = None
    cw_max_window_hours: int = Field(168, ge=1)
    cw_default_window_hours: int = Field(24, ge=1)
    cw_max_bytes_scanned: int = Field(5_000_000_000, ge=1)
    cw_poll_max_wait_s: int = Field(60, ge=0)
    cw_describe_fields_sample_size: int = Field(50, ge=1)
    cw_describe_fields_error_boost_size: int = Field(20, ge=0)
    # Cap on the serialized size of rows/events one CloudWatch call returns.
    cw_max_response_bytes: int = Field(1_000_000, ge=1)

    # New Relic (NerdGraph / NRQL)
    new_relic_api_key: SecretStr | None = None
    new_relic_account_id: str | None = None
    new_relic_region: str = "us"
    nr_max_window_hours: int = Field(168, ge=1)
    nr_default_window_hours: int = Field(24, ge=1)
    nr_max_rows: int = Field(500, ge=1)
    # Cap on the serialized size of rows one NRQL call returns.
    nr_max_response_bytes: int = Field(1_000_000, ge=1)

    # Datadog (logs, APM spans, metrics). Both keys are required: the API key
    # identifies the org, the application key carries the read permissions.
    dd_api_key: SecretStr | None = None
    dd_app_key: SecretStr | None = None
    dd_site: str = "datadoghq.com"
    dd_max_window_hours: int = Field(168, ge=1)
    dd_default_window_hours: int = Field(24, ge=1)
    # Logs/spans per search, metric names per listing, series per metrics query.
    dd_max_rows: int = Field(500, ge=1, le=1000)
    dd_max_response_bytes: int = Field(1_000_000, ge=1)

    # Ticket systems (Linear / Jira Cloud). Read tools only in this release.
    # auto: whichever one provider is configured; both or neither -> error
    # unless the call passes `provider`.
    ticket_provider: Literal["linear", "jira", "auto"] = "auto"
    linear_api_key: SecretStr | None = None
    jira_base_url: str | None = None
    jira_email: str | None = None
    jira_api_token: SecretStr | None = None
    ticket_max_results: int = Field(50, ge=1, le=100)
    ticket_max_response_bytes: int = Field(1_000_000, ge=1)
    # Per-field cap for a ticket description or one comment body.
    ticket_max_description_bytes: int = Field(32_768, ge=256)
    ticket_http_timeout_s: float = Field(15.0, gt=0)

    # trace_request (cross-source timeline). Every field can also be passed per
    # call; these are the defaults. A source with nothing configured is skipped.
    # Log groups to search; empty -> every group in CLOUDWATCH_ALLOWED_LOG_GROUP.
    trace_cw_log_groups: str = ""
    trace_cw_field: str = "requestId"
    trace_nr_event_type: str = "Log"
    trace_nr_field: str = "requestId"
    # Datadog search field: attributes take an @ prefix, reserved fields don't.
    trace_dd_field: str = "@requestId"
    # DB column / id type to search (e.g. "order_id"); empty -> DB is skipped
    # unless the call passes db_id_type.
    trace_db_id_type: str = ""
    # Per-source limit on how long trace_request waits before reporting a timeout.
    trace_source_timeout_s: float = Field(60.0, gt=0)
    trace_max_events: int = Field(500, ge=1)
    trace_max_response_bytes: int = Field(1_000_000, ge=1)

    # Response cache (core/response_cache.py). Only successful, already-
    # redacted responses for stable data are cached: catalog/inventory
    # metadata and CloudWatch Insights results for windows that have closed.
    # memory = per process (default); redis = shared across replicas and
    # restarts (needs REDIS_URL and `opsinsight-mcp[redis]`); none = off.
    cache_backend: Literal["memory", "redis", "none"] = "memory"
    # redis:// or rediss:// (TLS); may embed a password, so kept secret.
    redis_url: SecretStr | None = None
    redis_socket_timeout_s: float = Field(0.5, gt=0)
    # After a cache error, skip the cache for this long (fail open).
    cache_retry_after_s: float = Field(30.0, ge=0)
    cache_memory_max_entries: int = Field(1024, ge=1)
    # TTL for tables/columns, log groups, NR event types and attributes. 0 = off.
    cache_metadata_ttl_s: int = Field(600, ge=0)
    # TTL for Insights results whose window ended at least
    # CW_RESULT_CACHE_SETTLE_S ago (late-arriving logs settle first). 0 = off.
    cw_result_cache_ttl_s: int = Field(3600, ge=0)
    cw_result_cache_settle_s: int = Field(300, ge=0)

    # Server
    # Loopback by default. Binding anywhere else requires MCP_AUTH_TOKEN (or an
    # explicit ALLOW_UNAUTHENTICATED_HTTP=true for deployments behind an
    # authenticating proxy) — see core/transport_security.py.
    server_host: str = "127.0.0.1"
    server_port: int = Field(8001, ge=0, le=65535)
    server_path: str = "/mcp"
    # Bearer token required on every HTTP request when set. Ignored for stdio,
    # which trusts the local process that launched it.
    mcp_auth_token: SecretStr | None = None
    allow_unauthenticated_http: bool = False
    # Extra Host header values (comma-separated, e.g. "mcp.example.com") and
    # browser Origins accepted by the HTTP transport's DNS-rebinding guard, on
    # top of localhost/127.0.0.1/::1 and same-origin requests.
    server_allowed_hosts: str = ""
    server_allowed_origins: str = ""
    # Unset → each entry point's default: `investigation-server` serves HTTP
    # (Docker/hosted), `opsinsight-mcp` speaks stdio (launched by the client via uvx).
    mcp_transport: Literal["streamable-http", "stdio"] | None = None
    # Request rate limit across all clients (token bucket, every MCP request).
    # RATE_LIMIT_RPS=0 disables it.
    rate_limit_rps: float = Field(5.0, ge=0)
    rate_limit_burst: int = Field(20, ge=1)
    pii_redaction: bool = True
    log_level: str = "INFO"
    log_format: str = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"

    @model_validator(mode="after")
    def _default_windows_within_max(self) -> "Settings":
        for source in ("cw", "nr", "dd"):
            default = getattr(self, f"{source}_default_window_hours")
            maximum = getattr(self, f"{source}_max_window_hours")
            if default > maximum:
                raise ValueError(
                    f"{source.upper()}_DEFAULT_WINDOW_HOURS ({default}) exceeds "
                    f"{source.upper()}_MAX_WINDOW_HOURS ({maximum})."
                )
        return self

    @model_validator(mode="after")
    def _normalize_dd_site(self) -> "Settings":
        # DatadogClient rejects unknown sites before sending the keys anywhere.
        self.dd_site = self.dd_site.strip().lower() or DATADOG_SITES[0]
        return self

    @model_validator(mode="after")
    def _redis_backend_needs_url(self) -> "Settings":
        if self.cache_backend == "redis" and self.redis_url is None:
            raise ValueError("CACHE_BACKEND=redis requires REDIS_URL.")
        return self

    @model_validator(mode="after")
    def _jira_base_url_is_https(self) -> "Settings":
        # Settings-only (no tool takes a URL), and https so the Basic-auth
        # token never crosses the wire in clear text.
        if self.jira_base_url:
            url = self.jira_base_url.strip().rstrip("/")
            if not url.lower().startswith("https://") or len(url) <= len("https://"):
                raise ValueError("JIRA_BASE_URL must be an https:// URL, e.g. https://your-org.atlassian.net")
            self.jira_base_url = url
        return self

    @model_validator(mode="after")
    def _fall_back_server_port_to_platform_port(self) -> "Settings":
        # Render/Railway/Heroku-style platforms assign a listen port via $PORT
        # and expect the app to bind it; only apply this when the operator
        # hasn't explicitly set SERVER_PORT themselves. This class's env
        # lookup is case-insensitive (case_sensitive=False above), and
        # model_fields_set records values supplied by any settings source.
        platform_port = os.environ.get("PORT")
        server_port_explicitly_set = "server_port" in self.model_fields_set
        if platform_port and not server_port_explicitly_set:
            try:
                self.server_port = int(platform_port)
            except ValueError:
                logging.getLogger("investigation_server.core.config").warning(
                    "$PORT=%r is not a valid integer — ignoring, using SERVER_PORT=%s",
                    platform_port,
                    self.server_port,
                )
        return self

    @model_validator(mode="after")
    def _warn_on_unread_legacy_aws_env_vars(self) -> "Settings":
        # CLOUDWATCH_ACCESS_KEY_ID/CLOUDWATCH_SECRET_ACCESS_KEY/CLOUDWATCH_REGION are the
        # only names this app reads (see integrations/cloudwatch/client.py) — deliberately,
        # with no AWS_* fallback. An operator upgrading from before that rename can still
        # have the old AWS_* names set in their environment/.env and get no signal that
        # they're now silently ignored (extra="ignore"), so warn instead of staying quiet.
        legacy_set = [v for v in _LEGACY_AWS_ENV_VARS if os.environ.get(v)]
        new_set = any([self.cloudwatch_access_key_id, self.cloudwatch_secret_access_key, self.cloudwatch_region])
        if legacy_set and not new_set:
            logging.getLogger("investigation_server.core.config").warning(
                "%s set but not read by this app — CloudWatch tools use "
                "CLOUDWATCH_ACCESS_KEY_ID/CLOUDWATCH_SECRET_ACCESS_KEY/CLOUDWATCH_REGION instead.",
                ", ".join(legacy_set),
            )
        return self

    @property
    def cloudwatch_effective_region(self) -> str | None:
        return self.cloudwatch_region

    @property
    def cloudwatch_effective_access_key_id(self) -> str | None:
        return self.cloudwatch_access_key_id

    @property
    def cloudwatch_effective_secret_access_key(self) -> SecretStr | None:
        return self.cloudwatch_secret_access_key

    @property
    def cw_log_group_allowlist_set(self) -> frozenset[str]:
        if not self.cloudwatch_allowed_log_group:
            return frozenset()
        return frozenset(
            item.strip() for item in self.cloudwatch_allowed_log_group.split(",") if item.strip()
        )

    @property
    def trace_cw_log_groups_list(self) -> list[str]:
        configured = [g.strip() for g in self.trace_cw_log_groups.split(",") if g.strip()]
        return configured or sorted(self.cw_log_group_allowlist_set)

    @property
    def db_dsn(self) -> str:
        return self.db_url.get_secret_value()

    @property
    def server_allowed_hosts_list(self) -> list[str]:
        return [item.strip() for item in self.server_allowed_hosts.split(",") if item.strip()]

    @property
    def server_allowed_origins_list(self) -> list[str]:
        return [item.strip() for item in self.server_allowed_origins.split(",") if item.strip()]

    @property
    def db_store_identifier_columns_set(self) -> frozenset[str]:
        return frozenset(
            item.strip() for item in self.db_store_identifier_columns.split(",") if item.strip()
        )

    @property
    def db_historical_schema_prefixes_set(self) -> frozenset[str]:
        return frozenset(
            item.strip() for item in self.db_historical_schema_prefixes.split(",") if item.strip()
        )

    @property
    def linear_configured(self) -> bool:
        return bool(self.linear_api_key and self.linear_api_key.get_secret_value())

    @property
    def jira_configured(self) -> bool:
        return bool(
            self.jira_base_url
            and self.jira_email
            and self.jira_api_token
            and self.jira_api_token.get_secret_value()
        )

    @property
    def dd_configured(self) -> bool:
        return all(key and key.get_secret_value().strip() for key in (self.dd_api_key, self.dd_app_key))

    @property
    def dd_api_url(self) -> str:
        return f"https://api.{self.dd_site}"

    @property
    def new_relic_graphql_url(self) -> str:
        if self.new_relic_region.lower() == "eu":
            return "https://api.eu.newrelic.com/graphql"
        return "https://api.newrelic.com/graphql"


@lru_cache
def get_settings() -> Settings:
    return Settings()
