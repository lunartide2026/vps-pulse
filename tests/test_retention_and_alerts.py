"""
Automated verification for VPSPulse:
1. Batch time-series ingestion & range query
2. Alert state machine (firing -> cooldown suppression -> resolved)
3. Batch retention delete + VACUUM (ANALYZE) dead-tuple cleanup
"""

import os
from datetime import datetime, timedelta, timezone

import httpx

BASE_URL = os.getenv("TEST_API_BASE_URL", "http://127.0.0.1:8081").rstrip("/")
AGENT_TOKEN = os.getenv("AGENT_TOKEN", "dev-agent-token-change-me")
HEADERS = {"X-Agent-Token": AGENT_TOKEN}


def main() -> None:
    with httpx.Client(timeout=15.0) as client:
        # 1. Health check
        r = client.get(f"{BASE_URL}/health")
        r.raise_for_status()
        print("[1/5] /health OK:", r.json())

        # 2. Ingest expired (10 days ago) and fresh metrics
        old_ts = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
        now_ts = datetime.now(timezone.utc).isoformat()
        node_payload = {
            "id": "test-node-01",
            "hostname": "test-node-01",
            "os_info": "Linux Test",
            "cpu_cores": 2,
            "total_memory_mb": 1024.0,
        }

        for i in range(5):
            r = client.post(
                f"{BASE_URL}/api/ingest/metrics",
                headers=HEADERS,
                json={
                    "node": node_payload,
                    "host_metric": {
                        "recorded_at": old_ts,
                        "cpu_percent": 20.0 + i,
                        "load_1m": 0.3,
                        "mem_used_mb": 300.0,
                        "mem_total_mb": 1024.0,
                        "mem_percent": 29.3,
                        "disk_used_gb": 5.0,
                        "disk_total_gb": 20.0,
                        "disk_percent": 25.0,
                    },
                    "containers": [],
                },
            )
            r.raise_for_status()

        # 3. Trigger CPU alert (95% > 85%) -> verify firing, then send again -> cooldown suppresses duplicate
        r = client.post(
            f"{BASE_URL}/api/ingest/metrics",
            headers=HEADERS,
            json={
                "node": node_payload,
                "host_metric": {
                    "recorded_at": now_ts,
                    "cpu_percent": 95.5,
                    "load_1m": 2.4,
                    "mem_used_mb": 420.0,
                    "mem_total_mb": 1024.0,
                    "mem_percent": 41.0,
                    "disk_used_gb": 5.1,
                    "disk_total_gb": 20.0,
                    "disk_percent": 25.5,
                },
                "containers": [
                    {
                        "container_id": "abc123",
                        "container_name": "demo-app",
                        "image": "python:3.12-slim",
                        "state": "running",
                        "status_text": "running",
                        "cpu_percent": 1.2,
                        "mem_used_mb": 64.0,
                        "mem_limit_mb": 1024.0,
                    }
                ],
            },
        )
        r.raise_for_status()
        first_alerts = r.json()["alerts_emitted"]
        assert first_alerts >= 1, f"Expected CPU alert to fire, got {first_alerts}"

        # Cooldown check: same breach immediately should emit 0 new alerts
        r2 = client.post(
            f"{BASE_URL}/api/ingest/metrics",
            headers=HEADERS,
            json={
                "node": node_payload,
                "host_metric": {
                    "recorded_at": now_ts,
                    "cpu_percent": 96.0,
                    "load_1m": 2.5,
                    "mem_used_mb": 420.0,
                    "mem_total_mb": 1024.0,
                    "mem_percent": 41.0,
                    "disk_used_gb": 5.1,
                    "disk_total_gb": 20.0,
                    "disk_percent": 25.5,
                },
                "containers": [],
            },
        )
        r2.raise_for_status()
        assert r2.json()["alerts_emitted"] == 0, f"Cooldown failed: {r2.json()}"
        print("[2/5] Alert firing + cooldown suppression OK")

        # 4. Recovery check: CPU drops to 18% -> resolves active alert
        r3 = client.post(
            f"{BASE_URL}/api/ingest/metrics",
            headers=HEADERS,
            json={
                "node": node_payload,
                "host_metric": {
                    "recorded_at": now_ts,
                    "cpu_percent": 18.0,
                    "load_1m": 0.2,
                    "mem_used_mb": 400.0,
                    "mem_total_mb": 1024.0,
                    "mem_percent": 39.0,
                    "disk_used_gb": 5.1,
                    "disk_total_gb": 20.0,
                    "disk_percent": 25.5,
                },
                "containers": [],
            },
        )
        r3.raise_for_status()
        assert r3.json()["alerts_emitted"] >= 1, "Expected CPU alert recovery event"
        print("[3/5] Alert recovery transition OK")

        # 5. Retention cleanup + VACUUM (ANALYZE)
        r4 = client.post(f"{BASE_URL}/api/maintenance/run?force_vacuum=true")
        r4.raise_for_status()
        maint = r4.json()
        assert maint["deleted"]["host_metrics"] >= 5, f"Expected >=5 expired rows deleted: {maint}"
        assert "host_metrics" in maint["vacuumed_tables"], f"Expected VACUUM on host_metrics: {maint}"
        print("[4/5] Batch retention delete + VACUUM (ANALYZE) OK:", maint["deleted"])

        # 6. Verify range query
        r5 = client.get(f"{BASE_URL}/api/metrics/series?node_id=test-node-01&hours=1")
        r5.raise_for_status()
        series = r5.json()
        assert len(series) >= 3, f"Expected recent points in series, got {len(series)}"
        print(f"[5/5] Time-series range query OK ({len(series)} points)")

    print("ALL VERIFICATION CHECKS PASSED!")


if __name__ == "__main__":
    main()
