"""Dependency-free readiness probe for the verifier process."""
import time
from pathlib import Path

READY_FILE = Path("/tmp/agentgate-verifier-ready")  # nosec B108
READY_MAX_AGE = 45


def ready() -> bool:
    try:
        age = time.monotonic() - float(READY_FILE.read_text(encoding="ascii"))
        return 0 <= age <= READY_MAX_AGE
    except (OSError, ValueError):
        return False


if __name__ == "__main__":
    raise SystemExit(0 if ready() else 1)
