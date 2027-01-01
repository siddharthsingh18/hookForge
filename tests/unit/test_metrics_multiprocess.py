"""Unit tests for Prometheus multiprocess aggregation and shard cleanup."""

import os
import subprocess
import sys
from pathlib import Path

from prometheus_client import generate_latest


def test_multiprocess_metrics_aggregate_across_worker_processes(tmp_path: Path) -> None:
    mp_dir = tmp_path / "prom"
    mp_dir.mkdir()
    child_code = """
import os
from relay.core.metrics import EVENTS_INGESTED, HTTP_REQUESTS
EVENTS_INGESTED.inc(2)
HTTP_REQUESTS.labels(method="POST", route="/v1/events", status="201").inc(3)
"""
    env = os.environ.copy()
    env["PROMETHEUS_MULTIPROC_DIR"] = str(mp_dir)

    for _ in range(2):
        proc = subprocess.run(  # noqa: S603
            [sys.executable, "-c", child_code],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr

    assert list(mp_dir.glob("counter_*.db"))

    agg_code = """
from prometheus_client import generate_latest
from relay.core.metrics import build_scrape_registry
print(generate_latest(build_scrape_registry()).decode())
"""
    proc = subprocess.run(  # noqa: S603
        [sys.executable, "-c", agg_code],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    output = proc.stdout
    assert "relay_events_ingested_total 4.0" in output
    assert 'relay_http_requests_total{method="POST",route="/v1/events",status="201"} 6.0' in output
    assert "relay_queue_depth" not in output

    # Also verify mark_process_dead cleans up live gauge shards cleanly.
    fake_pid = 999999
    shard = mp_dir / f"gauge_liveall_{fake_pid}.db"
    shard.write_bytes(b"")
    monkey_env_prev = os.environ.get("PROMETHEUS_MULTIPROC_DIR")
    os.environ["PROMETHEUS_MULTIPROC_DIR"] = str(mp_dir)
    try:
        from relay.core.metrics import mark_process_dead

        mark_process_dead(fake_pid)
        assert not shard.exists()
        assert generate_latest(
            __import__(
                "relay.core.metrics", fromlist=["build_scrape_registry"]
            ).build_scrape_registry()
        )
    finally:
        if monkey_env_prev is None:
            os.environ.pop("PROMETHEUS_MULTIPROC_DIR", None)
        else:
            os.environ["PROMETHEUS_MULTIPROC_DIR"] = monkey_env_prev


def test_ensure_api_multiproc_dir_prepares_and_cleans_shards(tmp_path: Path) -> None:
    from relay.api.__main__ import ensure_api_multiproc_dir

    mp_dir = tmp_path / "api-prom"
    mp_dir.mkdir()
    stale = mp_dir / "counter_12345.db"
    stale.write_bytes(b"stale")
    prev = os.environ.get("PROMETHEUS_MULTIPROC_DIR")
    try:
        resolved = ensure_api_multiproc_dir(str(mp_dir), workers=2)
        assert resolved == str(mp_dir)
        assert not stale.exists()
        assert os.environ.get("PROMETHEUS_MULTIPROC_DIR") == str(mp_dir)
    finally:
        if prev is None:
            os.environ.pop("PROMETHEUS_MULTIPROC_DIR", None)
        else:
            os.environ["PROMETHEUS_MULTIPROC_DIR"] = prev


def test_importing_metrics_creates_missing_multiproc_dir(tmp_path: Path) -> None:
    mp_dir = tmp_path / "nested" / "prom-dir"
    env = os.environ.copy()
    env["PROMETHEUS_MULTIPROC_DIR"] = str(mp_dir)
    proc = subprocess.run(
        [sys.executable, "-c", "import relay.api.__main__"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert mp_dir.is_dir()
