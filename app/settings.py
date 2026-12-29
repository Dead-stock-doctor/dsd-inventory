"""Settings for inventory, read from the environment (see .env.example)."""
from pydantic_settings import BaseSettings, SettingsConfigDict

from dsd_common.secrets import load_key_vault

load_key_vault()  # D52: secrets from Azure Key Vault when AZURE_KEYVAULT_URL is set, else .env


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    env: str = "dev"
    log_level: str = "INFO"
    database_url: str = "postgresql+asyncpg://dsd:dsd@db:5432/dsd"
    redis_url: str = "redis://redis:6379/0"
    simulator_url: str = "http://simulator:8004"
    store_id: str = "store-1"
    sim_seed: int = 42
    seed_days: int = 30  # days of deliveries stocked into an empty store


settings = Settings()
