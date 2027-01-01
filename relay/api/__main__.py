"""API server entrypoint: ``python -m relay.api``.

Prepares ``PROMETHEUS_MULTIPROC_DIR`` before Uvicorn spawns worker processes so
multiprocess Prometheus collectors start cleanly without stale PID shards.
"""

import os
import tempfile

import uvicorn

from relay.core.config import get_settings
from relay.core.metrics import multiproc_dir, prepare_multiproc_dir


def ensure_api_multiproc_dir(configured_dir: str | None, *, workers: int) -> str | None:
    """Resolve and clean the multiprocess directory when multi-worker mode is active."""
    target = configured_dir or multiproc_dir()
    if target is None and workers > 1:
        target = os.path.join(tempfile.gettempdir(), "relay-prom")
    if target is None:
        return None
    prepare_multiproc_dir(target, clean=True)
    return target


def main() -> None:
    settings = get_settings()
    ensure_api_multiproc_dir(settings.prometheus_multiproc_dir, workers=settings.api_workers)
    uvicorn.run(
        "relay.main:create_app",
        factory=True,
        host=settings.api_host,
        port=settings.api_port,
        workers=settings.api_workers,
        access_log=False,
    )


if __name__ == "__main__":
    main()
