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


def test_worker_metrics_server_fails_closed_and_enforces_cidr_plus_bearer() -> None:
    import base64

    import httpx

    from relay.core.config import Settings
    from relay.core.metrics import start_metrics_wsgi_server

    prod_key = base64.b64encode(b"m" * 32).decode()
    prod_base = {
        "environment": "production",
        "jwt_secret": "x" * 40,
        "encryption_key": prod_key,
    }

    closed = start_metrics_wsgi_server(0, Settings.model_validate(prod_base), host="127.0.0.1")
    try:
        r = httpx.get(f"http://127.0.0.1:{closed.server_port}/metrics")
        assert r.status_code == 404
    finally:
        closed.shutdown()
        closed.server_close()

    token_and_cidr = Settings.model_validate(
        {
            **prod_base,
            "metrics_auth_token": "prom-scrape-secret-token",
            "metrics_allow_cidrs": ["127.0.0.1/32"],
        }
    )
    authed = start_metrics_wsgi_server(0, token_and_cidr, host="127.0.0.1")
    try:
        base_url = f"http://127.0.0.1:{authed.server_port}"
        assert httpx.get(f"{base_url}/other").status_code == 404
        unauth = httpx.get(f"{base_url}/metrics")
        assert unauth.status_code == 401
        assert unauth.headers.get("WWW-Authenticate") == "Bearer"
        bad = httpx.get(f"{base_url}/metrics", headers={"Authorization": "Bearer wrong"})
        assert bad.status_code == 401
        ok = httpx.get(
            f"{base_url}/metrics",
            headers={"Authorization": "Bearer prom-scrape-secret-token"},
        )
        assert ok.status_code == 200
    finally:
        authed.shutdown()
        authed.server_close()

    wrong_cidr = Settings.model_validate(
        {
            **prod_base,
            "metrics_auth_token": "prom-scrape-secret-token",
            "metrics_allow_cidrs": ["10.99.0.0/16"],
        }
    )
    blocked = start_metrics_wsgi_server(0, wrong_cidr, host="127.0.0.1")
    try:
        denied = httpx.get(
            f"http://127.0.0.1:{blocked.server_port}/metrics",
            headers={"Authorization": "Bearer prom-scrape-secret-token"},
        )
        assert denied.status_code == 404
    finally:
        blocked.shutdown()
        blocked.server_close()
