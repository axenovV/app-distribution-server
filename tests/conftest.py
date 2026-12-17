"""Always use a disposable store and synthetic credentials, including on developer machines."""

import os
import secrets
from tempfile import TemporaryDirectory

_store = TemporaryDirectory(prefix="distribution-tests-")
os.environ.update(
    STORAGE_URL=f"osfs://{_store.name}",
    APP_BASE_URL="https://test.example",
    UPLOADS_SECRET_AUTH_TOKEN=secrets.token_urlsafe(32),
    HISTORY_PROJECT_TOKENS="{}",
    AWS_EC2_METADATA_DISABLED="true",
)
