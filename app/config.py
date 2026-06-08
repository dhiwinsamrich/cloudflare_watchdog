from typing import List
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    cloudflare_account_id: str
    cloudflare_api_token: str
    telegram_bot_token: str
    telegram_chat_id: str
    watchlist_domains: str = ""
    # Optimal: 10s (10% of rate limit with 4 domains). Min safe = ceil(domains/4) seconds.
    watch_interval_seconds: int = 10
    # Daily summary time in 24h format HH:MM (server local time)
    daily_summary_time: str = "10:00"

    @property
    def watchlist(self) -> List[str]:
        return [d.strip() for d in self.watchlist_domains.split(",") if d.strip()]


settings = Settings()
