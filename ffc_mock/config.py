import os
from dataclasses import dataclass, field


def _split(value: str) -> list[str]:
    return [p.strip() for p in value.split(",") if p.strip()]


@dataclass
class Settings:
    # Where webhooks are sent
    webhook_base_url: str = field(
        default_factory=lambda: os.getenv("WEBHOOK_BASE_URL", "http://localhost:8000").rstrip("/")
    )
    # If set, requests to the FFC API must carry a matching fulfilmentcrowd-api-key.
    api_key: str = field(default_factory=lambda: os.getenv("FFC_API_KEY", ""))
    # If set, /admin and /trigger require this in the x-admin-token header.
    # Strongly recommended when exposing the mock through ngrok.
    admin_token: str = field(default_factory=lambda: os.getenv("MOCK_ADMIN_TOKEN", ""))
    # Optional JSON file merged over the built-in seed data on start/reset.
    seed_file: str = field(default_factory=lambda: os.getenv("FFC_MOCK_SEED", ""))
    # Paths that accept order submission (POST) and connection test (GET).
    order_submit_paths: list[str] = field(
        default_factory=lambda: _split(os.getenv("ORDER_SUBMIT_PATHS", "/api/orders,/"))
    )
    webhook_timeout: float = field(
        default_factory=lambda: float(os.getenv("WEBHOOK_TIMEOUT", "20"))
    )
    # Key for the Signature-Hmac256 header on webhooks. FFC's key is not known yet.
    webhook_signing_key: str = field(
        default_factory=lambda: os.getenv("WEBHOOK_SIGNING_KEY", "mock-signing-key")
    )
    # If set, added as ?token= to every webhook URL.
    webhook_token: str = field(default_factory=lambda: os.getenv("WEBHOOK_TOKEN", ""))


settings = Settings()
