"""Application settings loaded from environment (.env)."""

import base64
import binascii
import logging
import re
from functools import lru_cache
from urllib.parse import urlparse

from cryptography.fernet import Fernet
from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_DEFAULT_JWT_SECRET = "change-me-in-production"
_DEFAULT_OUTBOX_KEY = "vB38N4l1nnNNX-fEgdhxgLk37KFuWKBAhcTW1XZOrfc="
_WEAK_JWT_SECRETS = {
    _DEFAULT_JWT_SECRET,
    "secret",
    "password",
    "jwt-secret",
    "changeme",
}
logger = logging.getLogger(__name__)
_HEX_SECRET = re.compile(r"^[0-9a-fA-F]{64}$")
_BASE64URL_SECRET = re.compile(r"^[A-Za-z0-9_-]+={0,2}$")


def _decode_production_secret(secret: str) -> bytes | None:
    if _HEX_SECRET.fullmatch(secret):
        return bytes.fromhex(secret)
    if not _BASE64URL_SECRET.fullmatch(secret):
        return None
    padded = secret + "=" * (-len(secret) % 4)
    try:
        decoded = base64.b64decode(padded, altchars=b"-_", validate=True)
    except (binascii.Error, ValueError):
        return None
    return decoded if len(decoded) >= 32 else None


def _is_periodic(value: bytes) -> bool:
    return any(
        len(value) % period == 0 and value == value[:period] * (len(value) // period)
        for period in range(1, len(value) // 2 + 1)
    )


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    app_name: str = "Quant Agent Backend"
    version: str = "1.17.0"
    port: int = 8000
    # 运行环境：dev / production —— 用于生产收紧安全默认（CORS、JWT 密钥校验）
    app_env: str = "dev"

    # CORS：逗号分隔的来源列表
    cors_origins: str = "http://localhost:3000,http://127.0.0.1:3000"
    # 开发环境允许局域网 IP 访问前端（如 http://192.168.x.x:3000）
    cors_allow_private_lan: bool = True

    # Database
    database_url: str = "postgresql+psycopg2://postgres:postgres@localhost:5432/quant_agent"

    # Redis shared coordination. Empty URL keeps the deterministic in-process
    # fallback for local tests; production sets REDIS_REQUIRED=true.
    redis_url: str = ""
    redis_required: bool = False
    redis_key_prefix: str = "quant-agent"
    redis_socket_timeout_seconds: float = 2.0
    redis_quote_ttl_seconds: int = 604800
    redis_quote_l1_ttl_seconds: float = 1.0
    redis_scheduler_lease_seconds: int = 30
    redis_scheduler_renew_seconds: int = 10
    worker_heartbeat_ttl_seconds: int = 30
    readiness_startup_grace_seconds: int = 60

    # Optional paid PIT source. Historical status ingestion uses the compact
    # per-symbol namechange endpoint and never date-filters it (older rows may
    # have null announcement dates).
    tushare_token: str = ""
    tushare_base_url: str = "https://api.tushare.pro"
    tushare_timeout_seconds: float = 20.0

    # DeepSeek（OpenAI 兼容）
    deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-v4-flash"

    # JWT
    jwt_secret: str = "change-me-in-production"
    evolution_attestation_key: str = "dev-evolution-attestation-key"
    evolution_attestation_key_id: str = "dev-v1"
    evolution_attestation_previous_keys: str = ""
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 1440
    ws_ticket_expire_seconds: int = 120

    # Authentication abuse controls
    auth_trusted_proxies: str = ""
    auth_login_limit: int = 5
    auth_login_window_seconds: int = 900
    auth_login_lock_seconds: int = 900
    auth_register_limit: int = 10
    auth_register_window_seconds: int = 3600
    auth_auto_verify_registration: bool | None = None
    auth_verification_expire_hours: int = 24
    auth_verify_limit: int = 10
    auth_verify_window_seconds: int = 900
    auth_verify_lock_seconds: int = 900
    auth_outbox_encryption_key: str = _DEFAULT_OUTBOX_KEY
    auth_outbox_poll_seconds: int = 30
    auth_outbox_max_attempts: int = 6
    auth_outbox_retry_base_seconds: int = 60
    enable_auth_outbox_scheduler: bool = True
    enable_decision_notification_scheduler: bool = True
    enable_artifact_deletion_scheduler: bool = True
    enable_evolution_scheduler: bool = True
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_starttls: bool = True
    frontend_url: str = "http://localhost:3000"
    feishu_webhook_url: str = ""
    feishu_timeout_seconds: float = 5.0
    emt_enabled: bool = False
    emt_environment: str = "simulation"
    emt_strategy_id: str = ""
    emt_account_id: str = ""
    emt_token: str = ""
    emt_serv_addr: str = "127.0.0.1:7001"
    emt_max_orders_per_second: int = 5
    emt_bridge_lease_seconds: int = 30
    emt_simulation_confirmation: str = ""

    # 行情调度器
    enable_scheduler: bool = True
    quote_refresh_seconds: int = 10
    index_refresh_seconds: int = 30
    ws_push_seconds: int = 3
    # 模拟交易只接受 data asOf 与缓存刷新时间均未超过该阈值的快照。
    quote_trade_max_age_seconds: int = 60
    index_codes: str = "000001.SH,399001.SZ,399006.SZ"
    # 免费实时源限流/卡顿时的硬超时（秒）：超时即降级为空，避免请求/任务无限挂起。
    realtime_fetch_timeout_seconds: int = 20
    light_mode: bool = False
    light_ai_enabled: bool = False
    light_brief_ai_enabled: bool = False
    light_panel_ai_enabled: bool = False
    light_research_codes: str = ""
    light_expanded_codes: str = ""
    light_market_enabled: bool = False
    eod_mode: bool = False
    # CI / 离线环境可关闭所有按需实时抓取，仅读缓存与落库数据。
    enable_realtime_fetch: bool = True

    # 盘前早报（Phase 2）：每日定时生成全局早报
    enable_brief_scheduler: bool = True
    brief_cron_hour: int = 8
    brief_cron_minute: int = 30
    # 自选股 EOD 回填（日K/复权/资金流/财务/新闻，不含分钟）
    enable_watchlist_eod_backfill: bool = True
    watchlist_eod_cron_hour: int = 15
    watchlist_eod_cron_minute: int = 45
    watchlist_eod_lookback_days: int = 5
    # 自选股新闻定时刷新（07:00 / 18:00）
    enable_watchlist_news_refresh: bool = True
    watchlist_news_limit: int = 20
    # 早报「近期新闻」主窗口（小时）；窗口内无数据再按 max_fallback 回退
    brief_news_window_hours: int = 48
    # 回退最大年龄（小时）；再旧则标 recentMissing，禁止当近期新闻
    brief_news_max_fallback_age_hours: int = 168

    # RAG（检索增强）：可插拔 embedding 后端
    # embedding_provider: local（本地 sentence-transformers）/ api（OpenAI 兼容）
    embedding_provider: str = "local"
    embedding_model: str = "BAAI/bge-small-zh-v1.5"
    embedding_dim: int = 512
    embedding_api_base: str = ""
    embedding_api_key: str = ""
    rag_top_k: int = 5
    # RAG 总开关：关闭后早报/问答不做检索增强（不影响主流程）
    rag_enabled: bool = True
    # 启动时后台预热本地 embedding 模型（守护线程，不阻塞启动）
    embedding_warm_on_start: bool = True
    # 混合检索：向量召回 + 关键词(ILIKE)召回，用 RRF 融合排序（关闭则纯向量）
    rag_hybrid_enabled: bool = True
    # 混合检索每路候选池大小（融合后再截断到 rag_top_k）
    rag_hybrid_candidates: int = 20
    # HNSW 检索精度参数 ef_search（越大越准越慢；需已建 HNSW 索引才生效）
    rag_hnsw_ef_search: int = 64
    # embedding 分批大小（回填/长文切块）
    embedding_batch_size: int = 64

    # 进程角色：all=单体；api=只服务 HTTP/WS（不跑调度/预热/任务消费）；worker=后台
    process_role: str = "all"
    # 回测任务队列轮询间隔（秒）；PROCESS_ROLE=all|worker 时启用消费线程
    backtest_job_poll_seconds: float = 1.0
    # SQLAlchemy 连接池（多 worker / 长 AI 时显式上限，避免默认池被打满）
    db_pool_size: int = 5
    db_max_overflow: int = 10
    db_pool_recycle_seconds: int = 1800
    db_pool_timeout_seconds: int = 30

    # 深度研究：子问题上限 / 并发 / 总 deadline（秒，<=0 不限）
    research_max_subquestions: int = 4
    research_subquestion_concurrency: int = 2
    research_deadline_seconds: int = 180

    # 盘前早报生成引擎：graph（LangGraph 多智能体）/ single（单轮合成，兜底）
    brief_engine: str = "graph"
    # 多智能体早报 evaluator-optimizer 反思回环的最大修订轮数（0=关闭修订；上限见 brief_graph 封顶）
    brief_max_revisions: int = 1

    # AI 成本闸：每用户每日生成配额（防超额/滥用；<=0 表示不限），按昂贵程度分桶
    ai_daily_quota_chat: int = 100
    ai_daily_quota_research: int = 20
    ai_daily_quota_brief: int = 20
    # 重型生成（research/brief）两次之间的最小间隔秒（防连点；<=0 不限）
    ai_heavy_min_interval_sec: int = 5
    # 回测每用户每日配额（计算密集；<=0 不限）
    ai_daily_quota_backtest: int = 50

    # Consent-bound training data loop. Artifacts must stay outside public/static
    # roots and are never uploaded by the application.
    training_consent_policy_version: str = "2026-09-01"
    training_redaction_policy_version: str = "2026-09-01-v1"
    training_artifact_dir: str = "./var/training"
    training_trace_retention_days: int = 90
    training_redaction_blocked_terms: str = ""
    training_approved_tool_sources: str = (
        "akshare,baostock,efinance,ci_fixture,database,cache"
    )
    training_readiness_min_approved: int = 500
    training_readiness_min_per_task: int = 50
    training_readiness_min_validation: int = 100

    # Custom strategy signal sandbox. AST restrictions are mandatory; process
    # limits are defense-in-depth.
    strategy_sandbox_timeout_seconds: float = 2.0
    strategy_sandbox_memory_mb: int = 128
    strategy_sandbox_max_concurrency: int = 2
    full_a_backtest_chunk_sessions: int = 20
    backtest_job_lease_seconds: int = 300
    prediction_artifact_dir: str = "./var/prediction"
    prediction_rolling_years: int = 3
    prediction_cv_folds: int = 5
    prediction_embargo_sessions: int = 5
    prediction_ops_enabled: bool = False
    prediction_ops_codes: str = ""
    prediction_ops_provider: str = "lightgbm"
    prediction_training_weekday: str = "sat"
    prediction_training_hour: int = 9
    prediction_training_minute: int = 0
    prediction_inference_hour: int = 17
    prediction_inference_minute: int = 0
    prediction_ops_job_lease_seconds: int = 7200

    # 可观测（Sentry）：仅当 sentry_dsn 非空时启用；默认关、零开销、不外联
    sentry_dsn: str = ""
    sentry_traces_sample_rate: float = 0.0

    # 可观测（LangSmith）：仅当 langchain_api_key 非空时启用追踪
    langchain_tracing: bool = True
    langchain_api_key: str = ""
    langchain_endpoint: str = "https://api.smith.langchain.com"
    langchain_project: str = "brad-quant-agent"

    # LLMQuant Data（经官方 MCP server 取美国宏观快照，补早报"海外宏观"缺口）
    # 需 LLMQUANT_API_KEY（llmquantdata.com）+ 运行环境有 npx；缺任一则降级为空
    llmquant_enabled: bool = True
    llmquant_api_key: str = ""
    llmquant_base_url: str = "https://api.llmquantdata.com"
    # 必须钉死版本，禁止 `npx -y @pkg` 拉 latest（供应链风险）
    llmquant_mcp_package: str = "@llmquant/data-mcp@0.5.2"
    llmquant_macro_indicators: str = (
        "us.cpi.headline,us.pce.core,us.unemployment_rate,"
        "us.rates.fed_funds,us.yield.10y,us.yield_curve.10y_2y"
    )
    # 进程内 TTL 缓存秒数（默认 12h）：避免每次早报生成都 npx 取数 + 计费
    llmquant_cache_ttl_seconds: int = 43200
    # 量化知识背景（wiki 语义检索）：给「消息面/研究分析师」补概念背景
    llmquant_knowledge_enabled: bool = True
    llmquant_knowledge_topk: int = 4

    @property
    def is_production(self) -> bool:
        return self.app_env.strip().lower() in {"prod", "production"}

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def index_code_list(self) -> list[str]:
        return [c.strip() for c in self.index_codes.split(",") if c.strip()]

    @property
    def auth_trusted_proxy_list(self) -> tuple[str, ...]:
        return tuple(
            proxy.strip() for proxy in self.auth_trusted_proxies.split(",") if proxy.strip()
        )

    @property
    def llmquant_macro_list(self) -> list[str]:
        return [c.strip() for c in self.llmquant_macro_indicators.split(",") if c.strip()]

    @model_validator(mode="after")
    def _enforce_production_security(self) -> "Settings":
        if self.light_mode:
            self.eod_mode = True
            self.enable_realtime_fetch = False
            self.enable_evolution_scheduler = False
            self.prediction_ops_enabled = False
            self.llmquant_enabled = False
        role = self.process_role.strip().lower()
        if role not in {"all", "api", "worker"}:
            raise ValueError("PROCESS_ROLE 仅允许 all/api/worker")
        object.__setattr__(self, "process_role", role)
        if role in {"api", "worker"} and not self.redis_url.strip():
            raise ValueError("PROCESS_ROLE=api/worker 时必须配置 REDIS_URL")
        if self.redis_scheduler_lease_seconds < self.redis_scheduler_renew_seconds * 3:
            raise ValueError("REDIS_SCHEDULER_LEASE_SECONDS 必须至少为续租间隔的 3 倍")
        if self.strategy_sandbox_timeout_seconds <= 0:
            raise ValueError("STRATEGY_SANDBOX_TIMEOUT_SECONDS 必须大于 0")
        if self.strategy_sandbox_memory_mb < 64:
            raise ValueError("STRATEGY_SANDBOX_MEMORY_MB 必须至少为 64")
        if not 1 <= self.strategy_sandbox_max_concurrency <= 16:
            raise ValueError("STRATEGY_SANDBOX_MAX_CONCURRENCY 必须在 1 到 16")
        if not 1 <= self.full_a_backtest_chunk_sessions <= 60:
            raise ValueError("FULL_A_BACKTEST_CHUNK_SESSIONS 必须在 1 到 60")
        if self.backtest_job_lease_seconds < 60:
            raise ValueError("BACKTEST_JOB_LEASE_SECONDS 必须至少为 60")
        if not 3 <= self.prediction_rolling_years <= 5:
            raise ValueError("PREDICTION_ROLLING_YEARS 必须在 3 到 5")
        if not 2 <= self.prediction_cv_folds <= 10:
            raise ValueError("PREDICTION_CV_FOLDS 必须在 2 到 10")
        if not 1 <= self.prediction_embargo_sessions <= 20:
            raise ValueError("PREDICTION_EMBARGO_SESSIONS 必须在 1 到 20")
        if self.prediction_ops_provider not in {"lightgbm", "xgboost"}:
            raise ValueError("PREDICTION_OPS_PROVIDER 仅允许 lightgbm/xgboost")
        if self.prediction_training_weekday not in {
            "mon",
            "tue",
            "wed",
            "thu",
            "fri",
            "sat",
            "sun",
        }:
            raise ValueError("PREDICTION_TRAINING_WEEKDAY 无效")
        for value, name in (
            (self.prediction_training_hour, "PREDICTION_TRAINING_HOUR"),
            (self.prediction_inference_hour, "PREDICTION_INFERENCE_HOUR"),
        ):
            if not 0 <= value <= 23:
                raise ValueError(f"{name} 必须在 0 到 23")
        for value, name in (
            (
                self.prediction_training_minute,
                "PREDICTION_TRAINING_MINUTE",
            ),
            (
                self.prediction_inference_minute,
                "PREDICTION_INFERENCE_MINUTE",
            ),
        ):
            if not 0 <= value <= 59:
                raise ValueError(f"{name} 必须在 0 到 59")
        if self.prediction_ops_job_lease_seconds < 300:
            raise ValueError("PREDICTION_OPS_JOB_LEASE_SECONDS 必须至少为 300")
        if self.jwt_algorithm != "HS256":
            raise ValueError("JWT_ALGORITHM 仅允许 HS256")
        if not 1 <= self.feishu_timeout_seconds <= 15:
            raise ValueError("FEISHU_TIMEOUT_SECONDS 必须在 1 到 15")
        if self.feishu_webhook_url:
            parsed = urlparse(self.feishu_webhook_url)
            if (
                parsed.scheme != "https"
                or parsed.hostname != "open.feishu.cn"
                or not parsed.path.startswith("/open-apis/bot/v2/hook/")
                or parsed.username
                or parsed.password
                or parsed.port not in {None, 443}
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError("FEISHU_WEBHOOK_URL 必须是飞书官方 HTTPS bot webhook")
        if self.emt_environment != "simulation":
            raise ValueError("M7 仅允许 EMT simulation 环境")
        if not 1 <= self.emt_max_orders_per_second <= 10:
            raise ValueError("EMT_MAX_ORDERS_PER_SECOND 必须在 1 到 10")
        if self.emt_bridge_lease_seconds < 15:
            raise ValueError("EMT_BRIDGE_LEASE_SECONDS 必须至少为 15")
        if self.emt_enabled and not (
            self.emt_strategy_id.strip()
            and self.emt_account_id.strip()
            and self.emt_token.strip()
            and self.emt_serv_addr.startswith(("127.0.0.1:", "localhost:"))
            and self.emt_simulation_confirmation
            == "I_HAVE_SELECTED_EASTMONEY_SIMULATION_ACCOUNT"
        ):
            raise ValueError("启用 EMT 必须配置官方终端策略/仿真账户/token/本地地址")
        if self.is_production:
            secret = self.jwt_secret
            normalized = secret.strip().lower()
            decoded = _decode_production_secret(secret)
            if (
                decoded is None
                or len(set(decoded)) < 16
                or _is_periodic(decoded)
                or normalized in _WEAK_JWT_SECRETS
                or "change-me" in normalized
            ):
                raise ValueError(
                    "生产环境 JWT_SECRET 必须是 64 位 hex 或解码后至少 32 字节的高熵 base64url"
                )
            attestation = _decode_production_secret(
                self.evolution_attestation_key
            )
            outbox_material = _decode_production_secret(
                self.auth_outbox_encryption_key
            )
            if (
                attestation is None
                or len(set(attestation)) < 16
                or _is_periodic(attestation)
            ):
                raise ValueError(
                    "生产环境 EVOLUTION_ATTESTATION_KEY 必须是独立高熵 32 字节密钥"
                )
            if attestation in {decoded, outbox_material}:
                raise ValueError(
                    "EVOLUTION_ATTESTATION_KEY 必须与 JWT/加密密钥分离"
                )
        elif self.jwt_secret == _DEFAULT_JWT_SECRET:
            logger.warning("开发环境正在使用默认 JWT_SECRET；不得用于生产")
        if not re.fullmatch(
            r"[A-Za-z0-9._-]{1,32}",
            self.evolution_attestation_key_id,
        ):
            raise ValueError("EVOLUTION_ATTESTATION_KEY_ID 格式无效")
        previous_ids = set()
        previous_materials = set()
        for item in filter(
            None,
            (
                value.strip()
                for value in self.evolution_attestation_previous_keys.split(
                    ","
                )
            ),
        ):
            key_id, separator, key = item.partition("=")
            key_material = _decode_production_secret(key)
            if (
                not separator
                or not re.fullmatch(r"[A-Za-z0-9._-]{1,32}", key_id)
                or key_id == self.evolution_attestation_key_id
                or key_id in previous_ids
                or (self.is_production and key_material is None)
                or (
                    self.is_production
                    and key_material
                    in {
                        decoded,
                        outbox_material,
                        attestation,
                        *previous_materials,
                    }
                )
            ):
                raise ValueError(
                    "EVOLUTION_ATTESTATION_PREVIOUS_KEYS 格式无效"
                )
            previous_ids.add(key_id)
            if key_material is not None:
                previous_materials.add(key_material)
        if self.auth_auto_verify_registration is None:
            object.__setattr__(
                self,
                "auth_auto_verify_registration",
                not self.is_production,
            )
        if self.is_production:
            if self.redis_required and not self.redis_url.strip():
                raise ValueError("REDIS_REQUIRED=true 时必须配置 REDIS_URL")
            if self.auth_auto_verify_registration:
                raise ValueError("生产环境禁止 AUTH_AUTO_VERIFY_REGISTRATION")
            if not (
                self.smtp_host.strip()
                and 1 <= self.smtp_port <= 65535
                and self.smtp_user.strip()
                and self.smtp_password
                and self.smtp_from.strip()
                and self.frontend_url.startswith("https://")
                and self.smtp_starttls
            ):
                raise ValueError("生产环境必须完整配置 SMTP、发件人和 FRONTEND_URL")
            if self.auth_outbox_encryption_key == _DEFAULT_OUTBOX_KEY:
                raise ValueError("生产环境必须配置独立 AUTH_OUTBOX_ENCRYPTION_KEY")
        try:
            Fernet(self.auth_outbox_encryption_key.encode())
        except (TypeError, ValueError) as exc:
            raise ValueError("AUTH_OUTBOX_ENCRYPTION_KEY 必须是合法 Fernet key") from exc
        return self


@lru_cache
def get_settings() -> "Settings":
    return Settings()


settings = get_settings()
