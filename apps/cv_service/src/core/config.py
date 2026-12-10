from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file="../../.env", env_file_encoding="utf-8", extra="ignore"
    )

    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_timeout_seconds: float = 22.0
    gemini_max_output_tokens: int = 1200

    blur_threshold: float = 80.0
    max_image_dimension: int = 1920
    max_image_side: int = 8192
    max_image_pixels: int = 25_000_000  # 25 MP máximo antes de decodificar con OpenCV
    max_pdf_pages: int = 20
    max_concurrent_cv_workers: int = 2

    max_file_size_bytes: int = 5 * 1024 * 1024  # 5 MB
    max_body_size_bytes: int = 5 * 1024 * 1024 + 65_536  # 5 MB + overhead multipart

    rate_limit_requests: int = 6
    rate_limit_window_seconds: int = 60
    rate_limit_max_keys: int = 2048

    allowed_origins: str = (
        "https://www.santiagoavirama.dev,https://santiagoavirama.dev,http://localhost:3000"
    )
    environment: str = "development"

    @property
    def allowed_origins_list(self) -> list[str]:
        return [o.strip() for o in self.allowed_origins.split(",") if o.strip()]


settings = Settings()
