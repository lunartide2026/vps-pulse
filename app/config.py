from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "postgresql+psycopg://pulse:pulse_secret_change_me@localhost:5432/vps_pulse"
    agent_token: str = "dev-agent-token-change-me"
    admin_username: str = "admin"
    admin_password: str = ""

    retention_days: int = 7
    retention_interval_seconds: int = 3600
    node_offline_seconds: int = 60

    default_probe_name: str = "ComfyForge Health"
    default_probe_url: str = ""

    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    webhook_url: str = ""
    webhook_type: str = "auto"  # auto | feishu | wecom | dingtalk | generic

    daily_report_enabled: bool = True
    daily_report_time: str = "09:00"  # HH:MM in local timezone
    daily_report_tz_offset_hours: int = 8  # Default UTC+8 (Beijing Time)

    @property
    def basic_auth_enabled(self) -> bool:
        return bool(self.admin_password.strip())

    @property
    def telegram_configured(self) -> bool:
        return bool(self.telegram_bot_token.strip() and self.telegram_chat_id.strip())

    @property
    def webhook_configured(self) -> bool:
        return bool(self.webhook_url.strip())


settings = Settings()
