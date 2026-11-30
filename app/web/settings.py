from pathlib import Path
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.config import BACKEND_DIR


class TelegramShiftAccess(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    telegram_id: int = Field(gt=0, lt=2**52)
    linked_profile_id: UUID
    sales_profile_id: UUID


class WebSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="CHAIKA_WEB_",
        env_file=BACKEND_DIR / ".env",
        extra="ignore",
        hide_input_in_errors=True,
    )
    supabase_url: str = "https://your-supabase.example"
    auth_admin_key: SecretStr = SecretStr("")
    anon_key: SecretStr = SecretStr("")
    origin: str = "http://127.0.0.1:8013"
    secure_cookie: bool = False
    session_days: int = Field(default=30, ge=1, le=90)
    frontend_dir: Path = BACKEND_DIR / "frontend/dist"
    max_login_attempts: int = Field(default=10, ge=1, le=100)
    deposits_api_url: str = "https://pay.chaika.team/api/v1"
    documents_api_url: str = "https://iiko.chaika.team/api/portal-documents"
    documents_enabled: bool = False
    shift_now_telegram_access: TelegramShiftAccess | None = None
    ha_bridge_enabled: bool = False
    ha_bridge_token_sha256: SecretStr = SecretStr("")
    ha_bridge_user_id: UUID | None = None
    ha_bridge_department_id: UUID | None = None
