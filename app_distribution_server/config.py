import json
import os
import re

from app_distribution_server.logger import logger

STORAGE_URL = os.getenv("STORAGE_URL", "osfs://./uploads")

UPLOADS_SECRET_AUTH_TOKEN = os.getenv("UPLOADS_SECRET_AUTH_TOKEN", "")


# Existing tokens and URLs keep using the original namespace. Different owners
# of the same bundle ID can opt into separate namespaces without changing the API.
def _project_tokens(default_token: str) -> dict[str, str]:
    projects: dict[str, str] = {}
    if default_token.strip():
        projects["default"] = default_token
    else:
        logger.warning("Default uploads disabled. Configure UPLOADS_SECRET_AUTH_TOKEN.")
    values = json.loads(os.getenv("HISTORY_PROJECT_TOKENS") or "{}")
    if not isinstance(values, dict):
        raise ValueError("HISTORY_PROJECT_TOKENS must be a JSON object")
    for name, token in values.items():
        if name == "default" or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name):
            raise ValueError("Invalid history project name")
        if not isinstance(token, str) or not token.strip() or token in projects.values():
            raise ValueError("Each project must have a distinct non-empty upload token")
        projects[name] = token
    return projects


PROJECT_TOKENS = _project_tokens(UPLOADS_SECRET_AUTH_TOKEN)

APP_BASE_URL = os.getenv("APP_BASE_URL", "http://localhost:8000").rstrip("/")
APP_VERSION = os.getenv("APP_VERSION") or "0.0.1-development"
APP_TITLE = os.getenv("APP_TITLE") or "iOS/Android app distribution server"

_raw_logo_url = os.getenv("LOGO_URL", "/static/logo.svg")
LOGO_URL: str | None = None if _raw_logo_url.lower() in ["", "0", "false"] else _raw_logo_url


def get_absolute_url(path: str) -> str:
    if not path.startswith("/"):
        path = f"/{path}"

    return f"{APP_BASE_URL}{path}"
