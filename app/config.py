"""Application settings loaded from environment variables."""

import logging
import secrets
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote_plus

from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger("naiteca")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Database. DATABASE_URL overrides the MySQL parts (tests and local dev).
    database_url: str | None = None
    mysql_host: str = "db"
    mysql_port: int = 3306
    mysql_database: str = "naiteca"
    mysql_user: str = "naiteca"
    mysql_password: str = ""

    # Authentication.
    jwt_secret_key: str = ""
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 60 * 24 * 30
    cookie_name: str = "naiteca_session"
    # None = secure only when the request arrived over HTTPS.
    cookie_secure: bool | None = None
    login_max_attempts: int = 5
    login_window_seconds: int = 900
    bcrypt_rounds: int = 12

    initial_admin_username: str = ""
    initial_admin_password: str = ""

    cors_origins: list[str] = []
    native_app_origins: list[str] = [
        "capacitor://localhost",
        "ionic://localhost",
        "https://localhost",
    ]
    docs_enabled: bool = False

    @property
    def allowed_cors_origins(self) -> list[str]:
        return list(dict.fromkeys([*self.cors_origins, *self.native_app_origins]))

    # Library storage.
    data_dir: Path = Path("/data")
    cache_dir: Path = Path("/cache")
    backup_dir: Path = Path("/backups")

    scan_on_startup: bool = False
    scan_interval_minutes: int = 0
    preview_page_chars: int = 1400
    preview_cache_max_mb: int = 2048
    nas_cache_max_mb: int = 2048
    nas_max_file_mb: int = 2048

    run_migrations_on_startup: bool = True

    @property
    def sqlalchemy_url(self) -> str:
        if self.database_url:
            return self.database_url
        user = quote_plus(self.mysql_user)
        password = quote_plus(self.mysql_password)
        return (
            f"mysql+pymysql://{user}:{password}@{self.mysql_host}:{self.mysql_port}"
            f"/{self.mysql_database}?charset=utf8mb4"
        )

    @property
    def is_mysql(self) -> bool:
        return self.sqlalchemy_url.startswith("mysql")


@lru_cache
def get_settings() -> Settings:
    return Settings()


@lru_cache
def get_jwt_secret() -> str:
    secret = get_settings().jwt_secret_key
    if secret:
        return secret
    logger.warning("JWT_SECRET_KEY is empty: using an ephemeral secret, sessions end on restart.")
    return secrets.token_urlsafe(48)
