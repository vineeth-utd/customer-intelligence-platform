from typing import Self
from urllib.parse import quote, urlparse

from pydantic import AliasChoices, Field, computed_field, model_validator
from pydantic_settings import BaseSettings

class Settings(BaseSettings):
    app_name: str = "Customer Intelligence Platform API"
    environment: str = "development"
    cors_allowed_origins: str = "http://localhost:5173,http://localhost:3000,http://127.0.0.1:5173,http://127.0.0.1:3000"

    auth_secret_key: str = "dev-insecure-secret-key-change-in-production"
    auth_token_expire_minutes: int = 1440

    postgres_host: str = "localhost"
    postgres_port: int = 5433
    postgres_user: str = "cip_user"
    postgres_password: str = "cip_password"
    postgres_db: str = "cip_db"
    postgres_test_db: str = "cip_test_db"
    test_database_url_override: str | None = Field(
        default=None,
        validation_alias=AliasChoices("test_database_url", "test_database_url_override"),
    )

    kafka_bootstrap_servers: str = "localhost:9092"
    kafka_merchant_events_topic: str = "cip.merchant.events"
    kafka_merchant_dlq_topic: str = "cip.merchant.events.dlq"
    kafka_shopper_events_topic: str = "cip.shopper.events"
    kafka_shopper_dlq_topic: str = "cip.shopper.events.dlq"
    kafka_campaign_events_topic: str = "cip.campaign.events"
    kafka_campaign_dlq_topic: str = "cip.campaign.events.dlq"
    kafka_product_events_topic: str = "cip.product.events"
    kafka_product_dlq_topic: str = "cip.product.events.dlq"
    kafka_default_partitions: int = 1
    kafka_default_replication_factor: int = 1
    kafka_consumer_max_poll_interval_ms: int = 300000
    kafka_consumer_max_poll_records: int = 100
    kafka_consumer_session_timeout_ms: int = 30000
    kafka_consumer_heartbeat_interval_ms: int = 10000
    kafka_merchant_consumer_group_id: str = "cip-merchant-event-consumer"
    kafka_product_consumer_group_id: str = "cip-product-event-consumer"
    kafka_shopper_consumer_group_id: str = "cip-shopper-event-consumer"
    kafka_campaign_consumer_group_id: str = "cip-campaign-event-consumer"
    kafka_test_topic_prefix: str = "cip.test."
    kafka_test_group_prefix: str = "cip-test-"

    reference_resolution_timeout_seconds: float = 30.0
    reference_resolution_interval_seconds: float = 0.5

    merchant_generator_population_size: int = 50
    merchant_generator_tick_interval_seconds: float = 5.0
    merchant_generator_seed: int | None = None

    product_generator_products_per_merchant: int = 5
    product_generator_variants_per_product: int = 3
    product_generator_tick_interval_seconds: float = 5.0
    product_generator_seed: int | None = None

    analytics_job_lookback_days: int = 1
    journey_max_window_days: int = 7

    llm_provider: str = "groq"
    groq_api_key: str | None = None
    groq_model: str = "qwen/qwen3.8-27b"
    groq_base_url: str = "https://api.groq.com/openai/v1"
    llm_request_timeout_seconds: float = 30.0
    llm_max_retries: int = 3
    llm_retry_initial_delay_seconds: float = 0.5
    llm_retry_backoff_factor: float = 2.0
    groq_requests_per_minute: int = Field(default=25, ge=1)
    groq_tokens_per_minute: int | None = Field(default=7000, ge=1)
    groq_estimated_output_tokens: int = Field(default=300, ge=1)
    groq_rate_limit_wait_timeout_seconds: float = Field(default=65.0, gt=0.0)
    groq_max_retry_delay_seconds: float = Field(default=60.0, ge=1.0)

    redis_host: str = "localhost"
    redis_port: int = Field(default=6379, ge=1, le=65535)
    redis_db: int = Field(default=0, ge=0)
    redis_password: str | None = None
    redis_rate_limit_key_prefix: str = "cip:llm:rate_limit"

    qdrant_host: str = "localhost"
    qdrant_port: int = 6333
    qdrant_grpc_port: int = 6334
    qdrant_api_key: str | None = None
    qdrant_timeout_seconds: float = 10.0
    qdrant_collection_name: str = "cip_knowledge"

    embedding_provider: str = "fastembed"
    embedding_model: str = "BAAI/bge-small-en-v1.5"
    embedding_dimension: int = 384

    knowledge_batch_size: int = Field(default=25, ge=1, le=200)
    knowledge_max_batches_per_run: int = Field(default=8, ge=1, le=50)
    knowledge_max_concurrency: int = Field(default=3, ge=1, le=5)
    knowledge_processing_stale_timeout_minutes: int = Field(default=30, ge=1)
    knowledge_max_consecutive_failures: int = Field(default=5, ge=1)
    knowledge_failed_retry_cooldown_minutes: int = Field(default=15, ge=0)

    class Config:
        env_file = ".env"

    @computed_field
    @property
    def database_url(self) -> str:
        return (
            f"postgresql+asyncpg://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    @computed_field
    @property
    def redis_url(self) -> str:
        if self.redis_password:
            encoded_pw = quote(self.redis_password, safe="")
            return f"redis://:{encoded_pw}@{self.redis_host}:{self.redis_port}/{self.redis_db}"
        return f"redis://{self.redis_host}:{self.redis_port}/{self.redis_db}"

    @computed_field
    @property
    def test_database_url(self) -> str:
        if self.test_database_url_override:
            return self.test_database_url_override
        return (
            f"postgresql+asyncpg://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_test_db}"
        )

    @model_validator(mode="after")
    def validate_test_database_configuration(self) -> Self:
        if not self.postgres_test_db or not self.postgres_test_db.strip():
            raise ValueError("postgres_test_db must not be empty.")
        if self.postgres_test_db == self.postgres_db:
            raise ValueError(
                f"postgres_test_db ('{self.postgres_test_db}') cannot be identical to postgres_db ('{self.postgres_db}')."
            )
        parsed = urlparse(self.test_database_url)
        target_db = parsed.path.lstrip("/")
        if not target_db:
            raise ValueError("test_database_url must specify a target database.")
        if target_db == self.postgres_db:
            raise ValueError(
                f"test_database_url points to the application database '{self.postgres_db}'. "
                f"Automated tests must run against a dedicated test database (e.g. '{self.postgres_test_db}')."
            )
        if not self.kafka_test_topic_prefix or not self.kafka_test_topic_prefix.strip():
            raise ValueError("kafka_test_topic_prefix must not be empty.")
        return self

    def configure_test_kafka(self) -> None:
        """Switch topic and consumer group configurations to isolated test targets."""
        self.kafka_merchant_events_topic = f"{self.kafka_test_topic_prefix}merchant.events"
        self.kafka_merchant_dlq_topic = f"{self.kafka_test_topic_prefix}merchant.events.dlq"
        self.kafka_shopper_events_topic = f"{self.kafka_test_topic_prefix}shopper.events"
        self.kafka_shopper_dlq_topic = f"{self.kafka_test_topic_prefix}shopper.events.dlq"
        self.kafka_campaign_events_topic = f"{self.kafka_test_topic_prefix}campaign.events"
        self.kafka_campaign_dlq_topic = f"{self.kafka_test_topic_prefix}campaign.events.dlq"
        self.kafka_product_events_topic = f"{self.kafka_test_topic_prefix}product.events"
        self.kafka_product_dlq_topic = f"{self.kafka_test_topic_prefix}product.events.dlq"

        self.kafka_merchant_consumer_group_id = f"{self.kafka_test_group_prefix}merchant-event-consumer"
        self.kafka_product_consumer_group_id = f"{self.kafka_test_group_prefix}product-event-consumer"
        self.kafka_shopper_consumer_group_id = f"{self.kafka_test_group_prefix}shopper-event-consumer"
        self.kafka_campaign_consumer_group_id = f"{self.kafka_test_group_prefix}campaign-event-consumer"

settings = Settings()

