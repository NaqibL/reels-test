"""Configuration read from environment variables (one Modal secret in production)."""
from __future__ import annotations

import os

from pydantic import BaseModel

# Largest file a bot can download through the standard Bot API (getFile).
TELEGRAM_DOWNLOAD_LIMIT = 20 * 1024 * 1024
# Largest single PUT that R2 accepts; bigger files would need multipart upload.
UPLOAD_SIZE_LIMIT = 5 * 1000**3
UPLOAD_LINK_TTL_S = 30 * 60
UPLOAD_MAX_FILES = 30


class Settings(BaseModel):
    telegram_bot_token: str
    telegram_webhook_secret: str
    owner_telegram_id: int
    r2_account_id: str
    r2_access_key_id: str
    r2_secret_access_key: str
    r2_bucket: str
    anthropic_api_key: str | None = None
    planner_model: str | None = None
    meta_app_id: str | None = None
    meta_app_secret: str | None = None
    ig_user_id: str | None = None
    graph_api_version: str | None = None
    db_path: str = "/data/reels.db"

    @property
    def instagram_configured(self) -> bool:
        return bool(self.meta_app_id and self.meta_app_secret and self.ig_user_id and self.graph_api_version)

    @classmethod
    def from_env(cls) -> "Settings":
        values = {name: os.environ.get(name.upper()) for name in cls.model_fields}
        return cls(**{k: v for k, v in values.items() if v not in (None, "")})
