"""Typed application configuration.

Values come from real environment variables first (as on AWS Lambda), then from
the local `.env` file for development. In the deployed Lambda, secrets are not
passed as plaintext env vars: if SSM_PREFIX is set, the parameters under that
Parameter Store path are loaded into the environment at startup (decrypted) and
then read below exactly like any other env var. Never hard-code secrets here.
"""
import os
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

_ENV_FILE = Path(__file__).parent / ".env"


def _load_ssm_parameters() -> None:
    """Deployed Lambda only: pull every parameter under SSM_PREFIX into the
    environment, decrypting SecureStrings. An env var already set wins (so an
    explicit override is never clobbered). No-op locally, where SSM_PREFIX is
    unset and boto3 may not be installed."""
    prefix = os.getenv("SSM_PREFIX")
    if not prefix:
        return
    import boto3  # bundled in the AWS Lambda Python image; not a local dependency

    ssm = boto3.client("ssm")
    for page in ssm.get_paginator("get_parameters_by_path").paginate(
        Path=prefix, WithDecryption=True
    ):
        for param in page["Parameters"]:
            name = param["Name"].rsplit("/", 1)[-1]
            os.environ.setdefault(name, param["Value"])


_load_ssm_parameters()


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(_ENV_FILE),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # App
    APP_ENV: str = "development"
    CORS_ALLOWED_ORIGINS: str = "http://localhost:5173,http://127.0.0.1:5173"

    # Database (Amazon RDS for MySQL)
    DB_HOST: str
    DB_PORT: int = 3306
    DB_NAME: str
    DB_USER: str
    DB_PASSWORD: str
    DB_SSL: bool = True
    # Verify the RDS server certificate chain + hostname (prod-grade TLS), trusting the CA
    # bundle at DB_SSL_CA (defaults to the bundled Amazon RDS global bundle). Set
    # DB_SSL_VERIFY=false only to fall back to an unverified-but-encrypted channel.
    DB_SSL_VERIFY: bool = True
    DB_SSL_CA: str = str(Path(__file__).parent / "certs" / "rds-global-bundle.pem")

    # Auth
    JWT_SECRET: str
    JWT_ALGORITHM: str = "HS256"
    JWT_EXPIRES_MINUTES: int = 60

    @property
    def cors_origins(self) -> list[str]:
        return [o.strip() for o in self.CORS_ALLOWED_ORIGINS.split(",") if o.strip()]


settings = Settings()
