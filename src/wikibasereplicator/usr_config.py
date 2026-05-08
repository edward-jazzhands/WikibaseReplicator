# standard library
from typing import Any, TYPE_CHECKING
from pathlib import Path

# third party
from pydantic import field_validator, Field
import pydantic
from pydantic_settings import BaseSettings, SettingsConfigDict

if TYPE_CHECKING:
    import structlog


class Config(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        frozen=True,
        populate_by_name=True,
    )

    # ╔═════════════════════════╗
    # ║    Wikidata (Source)    ║
    # ╚═════════════════════════╝
    wikidata_agent_header: str = Field(alias="WIKIDATA_AGENT_HEADER")
    "User-Agent header for Wikidata API requests"

    wikidata_api_url: str = Field(alias="WIKIDATA_API_URL")
    """Source Wikidata API endpoint. Example: https://www.wikidata.org/w/api.php"""

    wikidata_sparql_url: str = Field(alias="WIKIDATA_SPARQL_URL")
    """Source Wikidata SPARQL endpoint. Example: https://query.wikidata.org/sparql"""

    wikidata_bot_username: str = Field(alias="WIKIDATA_BOT_USERNAME")
    wikidata_bot_password: str = Field(alias="WIKIDATA_BOT_PASSWORD")

    # ╔═════════════════════════╗
    # ║      Local Instance     ║
    # ╚═════════════════════════╝
    local_agent_header: str = Field(alias="LOCAL_AGENT_HEADER")
    "User-Agent header for local Wikibase API requests"

    local_api_url: str = Field(alias="LOCAL_API_URL")
    "Local Wikibase mediawiki URL. Example: http://wikibase/w/api.php"

    local_sparql_url: str = Field(alias="LOCAL_SPARQL_URL")
    "Local Wikibase Query Service API endpoint. Example: http://wdqs:9999/bigdata/sparql"

    local_storage_path: Path = Field(alias="LOCAL_STORAGE_PATH")
    "Local storage directory (Path object) for the backend. Normally ~/eventacarta"

    local_bot_username: str = Field(alias="LOCAL_BOT_USERNAME")
    local_bot_password: str = Field(alias="LOCAL_BOT_PASSWORD")

    # ╔═════════════════════════╗
    # ║   Environment Config    ║
    # ╚═════════════════════════╝
    env_type: str = Field(alias="ENVIRONMENT")
    "Environment type (development, production, etc.)"

    log_level: str = Field(alias="LOG_LEVEL")
    "Lowercase or uppercase. 'debug', 'info', 'warning', 'error', 'critical'"

    # Debugging options
    print_tracebacks: bool = Field(alias="PRINT_TRACEBACKS")
    crash_on_failure: bool = Field(alias="CRASH_ON_FAILURE")
    pause_on_errors: bool = Field(alias="PAUSE_ON_ERRORS")
    insert_stage_pauses: bool = Field(alias="INSERT_STAGE_PAUSES")
    local_wdqs_enabled: bool = Field(alias="LOCAL_WDQS_ENABLED")
    reset_mapping_tables: bool = Field(alias="RESET_MAPPING_TABLES_ON_LAUNCH")

    # Performance / limits
    batch_limit: int = Field(alias="BATCH_LIMIT")
    "Property batch limit for debugging. Use 0 for no limit"

    thread_pool_size: int = Field(alias="THREAD_POOL_SIZE")
    "Number of threads to use in the thread pool. Normally about 8-10 is fine."

    use_cached_results: bool = Field(alias="USED_CACHED_RESULTS")
    """Whether to re-use results from hitting the Wikidata API. Will cause
    errors if parameters change."""

    # Behavior / performance tuning
    wikidata_api_delay: float = Field(alias="WIKIDATA_API_DELAY", ge=0)
    "Seconds to wait between Wikidata API calls — be a good citizen"

    wikidata_api_attempts: int = Field(alias="WIKIDATA_API_ATTEMPTS", ge=1)
    "How many times to retry a request to the Wikidata API"

    wikidata_rate_limited_wait: int = Field(alias="WIKIDATA_RATE_LIMITED_WAIT", ge=0)
    "How many seconds to wait if we get rate limited by Wikidata"

    local_write_delay: float = Field(alias="LOCAL_WRITE_DELAY", ge=0)
    "Initial seconds to wait between writes to the local instance (doubles on each attempt)"

    local_write_attempts: int = Field(alias="LOCAL_WRITE_ATTEMPTS", ge=1)
    "How many times to retry a write to the local instance with WikibaseIntegrator"

    @field_validator("local_storage_path", mode="before")
    @classmethod
    def expand_storage_path(cls, v: Any) -> Path:
        return Path(v).expanduser()

    @field_validator("log_level")
    @classmethod
    def validate_log_level(cls, v: str) -> str:
        valid = {"debug", "info", "warning", "error", "critical"}
        if v.lower() not in valid:
            raise ValueError(f"log_level must be one of {valid}, got {v!r}")
        return v.lower()

    @field_validator("thread_pool_size")
    @classmethod
    def validate_thread_pool_size(cls, v: int) -> int:
        if v < 1:
            raise ValueError(f"thread_pool_size must be >= 1, got {v}")
        return v

    @field_validator("env_type")
    @classmethod
    def validate_env_type(cls, v: str) -> str:
        valid = {"development", "production", "staging", "test"}
        if v.lower() not in valid:
            raise ValueError(f"env_type must be one of {valid}, got {v!r}")
        return v.lower()

    def setup_local_storage(self, log: "structlog.BoundLogger") -> None:
        """Deferred until after the logger is initialized."""
        try:
            self.local_storage_path.mkdir(parents=True, exist_ok=True)
        except Exception:
            log.error("Could not create local storage path. Aborting - See traceback.")
            raise

        try:
            test_file = self.local_storage_path / "test.txt"
            test_file.touch()
            log.info("Confirmed local storage path is writable")
            test_file.unlink()
        except Exception:
            log.error("Could not create local storage file. Aborting - See traceback.")
            raise


try:
    # This is fine - Pyright doesn't understand the
    # pydantic_settings package reads from the .env file
    CFG = Config()  # type: ignore
except pydantic.ValidationError as e:
    print(f"Error validating config: {e}\n")
    raise
