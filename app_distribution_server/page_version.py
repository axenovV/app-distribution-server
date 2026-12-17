"""Use the same revision on all workers serving a given set of UI files."""

from hashlib import sha256
from pathlib import Path


def page_version(root: Path) -> str:
    digest = sha256()
    for pattern in ("templates/*.html", "static/*.css", "static/*.js"):
        for path in sorted(root.glob(pattern)):
            digest.update(path.relative_to(root).as_posix().encode())
            digest.update(b"\0")
            digest.update(sha256(path.read_bytes()).digest())
    return digest.hexdigest()[:16]


# The deployment image is immutable. Hash its public UI files only once at startup.
PAGE_VERSION = page_version(Path(__file__).resolve().parent.parent)
