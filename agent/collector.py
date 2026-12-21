import logging
import os
import platform
import socket
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import docker
import httpx
import psutil

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("vps_pulse.agent")

API_BASE_URL = os.getenv("API_BASE_URL", "http://api:8000").rstrip("/")
AGENT_TOKEN = os.getenv("AGENT_TOKEN", "dev-agent-token-change-me")
NODE_ID = os.getenv("NODE_ID", socket.gethostname())
NODE_HOSTNAME = os.getenv("NODE_HOSTNAME", socket.gethostname())
COLLECT_INTERVAL = int(os.getenv("COLLECT_INTERVAL_SECONDS", "15"))
PROBE_INTERVAL = int(os.getenv("PROBE_INTERVAL_SECONDS", "30"))
HOST_ROOTFS = os.getenv("HOST_ROOTFS", "/host/rootfs")


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _disk_path() -> str:
    return HOST_ROOTFS if Path(HOST_ROOTFS).exists() else "/"


def _read_load_1m() -> float:
    try:
        return round(os.getloadavg()[0], 2)
    except (AttributeError, OSError):
        return 0.0


class HostCollector:
    def __init__(self) -> None:
        self._last_net = psutil.net_io_counters()
        self._last_net_ts = time.monotonic()
        # Prime cpu_percent baseline
        psutil.cpu_percent(interval=None)
        self._docker_client = self._init_docker()

    @staticmethod
    def _init_docker():
        try:
            client = docker.from_env(timeout=5)
            client.ping()
            logger.info("Connected to Docker daemon via socket.")
            return client
        except Exception as exc:
            logger.warning("Docker socket unavailable (container collection disabled): %s", exc)
            return None

    def collect_node_info(self) -> dict[str, Any]:
        vm = psutil.virtual_memory()
        return {
            "id": NODE_ID,
            "hostname": NODE_HOSTNAME,
            "os_info": f"{platform.system()} {platform.release()}",
            "cpu_cores": psutil.cpu_count(logical=True) or 1,
            "total_memory_mb": round(vm.total / (1024 * 1024), 1),
        }

    def collect_host_metric(self) -> dict[str, Any]:
        cpu_pct = round(psutil.cpu_percent(interval=None), 2)
        vm = psutil.virtual_memory()
        sm = psutil.swap_memory()
        du = psutil.disk_usage(_disk_path())

        now_mono = time.monotonic()
        net = psutil.net_io_counters()
        elapsed = max(now_mono - self._last_net_ts, 0.5)
        rx_kbps = max(0.0, (net.bytes_recv - self._last_net.bytes_recv) / 1024.0 / elapsed)
        tx_kbps = max(0.0, (net.bytes_sent - self._last_net.bytes_sent) / 1024.0 / elapsed)
        self._last_net = net
        self._last_net_ts = now_mono

        return {
            "recorded_at": utcnow_iso(),
            "cpu_percent": cpu_pct,
            "load_1m": _read_load_1m(),
            "mem_used_mb": round((vm.total - vm.available) / (1024 * 1024), 1),
            "mem_total_mb": round(vm.total / (1024 * 1024), 1),
            "mem_percent": round(vm.percent, 2),
            "swap_used_mb": round(sm.used / (1024 * 1024), 1),
            "swap_total_mb": round(sm.total / (1024 * 1024), 1),
            "disk_used_gb": round(du.used / (1024**3), 2),
            "disk_total_gb": round(du.total / (1024**3), 2),
            "disk_percent": round(du.percent, 2),
            "net_rx_kbps": round(rx_kbps, 2),
            "net_tx_kbps": round(tx_kbps, 2),
        }

    def collect_containers(self) -> list[dict[str, Any]]:
        if self._docker_client is None:
            return []
        snapshots: list[dict[str, Any]] = []
        try:
            containers = self._docker_client.containers.list(all=True)
            for c in containers:
                try:
                    attrs = c.attrs or {}
                    state_obj = attrs.get("State", {})
                    state = str(state_obj.get("Status") or c.status or "unknown")
                    image_name = str(attrs.get("Config", {}).get("Image", "")) or str(attrs.get("Image", ""))[:24]

                    cpu_pct = 0.0
                    mem_used_mb = 0.0
                    mem_limit_mb = 0.0
                    if state == "running":
                        try:
                            st = c.stats(stream=False)
                            mem_stats = st.get("memory_stats", {})
                            usage = float(mem_stats.get("usage", 0))
                            cache = float(mem_stats.get("stats", {}).get("inactive_file", 0))
                            mem_used_mb = round(max(0.0, usage - cache) / (1024 * 1024), 2)
                            mem_limit_mb = round(float(mem_stats.get("limit", 0)) / (1024 * 1024), 1)

                            cpu_delta = float(st["cpu_stats"]["cpu_usage"]["total_usage"]) - float(
                                st["precpu_stats"]["cpu_usage"]["total_usage"]
                            )
                            sys_delta = float(st["cpu_stats"].get("system_cpu_usage", 0)) - float(
                                st["precpu_stats"].get("system_cpu_usage", 0)
                            )
                            online_cpus = int(
                                st["cpu_stats"].get("online_cpus")
                                or len(st["cpu_stats"]["cpu_usage"].get("percpu_usage") or [1])
                            )
                            if sys_delta > 0 and cpu_delta >= 0:
                                cpu_pct = round((cpu_delta / sys_delta) * online_cpus * 100.0, 2)
                        except Exception:
                            pass

                    snapshots.append(
                        {
                            "container_id": c.short_id,
                            "container_name": c.name,
                            "image": image_name,
                            "state": state,
                            "status_text": str(state_obj.get("Status", c.status)),
                            "cpu_percent": cpu_pct,
                            "mem_used_mb": mem_used_mb,
                            "mem_limit_mb": mem_limit_mb,
                        }
                    )
                except Exception as inner_exc:
                    logger.warning("Skipping container %s due to error: %s", getattr(c, "name", "?"), inner_exc)
        except Exception as exc:
            logger.warning("Failed to collect Docker containers: %s", exc)
        return snapshots


def run_probes(client: httpx.Client, headers: dict[str, str]) -> None:
    resp = client.get(f"{API_BASE_URL}/api/ingest/probes", headers=headers, timeout=8.0)
    resp.raise_for_status()
    targets = resp.json()
    if not targets:
        return

    results: list[dict[str, Any]] = []
    for t in targets:
        t0 = time.monotonic()
        is_up = False
        status_code = None
        err = None
        try:
            r = client.request(
                method=t.get("method", "GET"),
                url=t["url"],
                timeout=max(0.5, t.get("timeout_ms", 5000) / 1000.0),
                follow_redirects=True,
            )
            status_code = r.status_code
            is_up = r.status_code == int(t.get("expected_status", 200))
            if not is_up:
                err = f"Expected HTTP {t.get('expected_status', 200)}, got {r.status_code}"
        except Exception as exc:
            err = str(exc)[:300]

        latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
        results.append(
            {
                "target_id": t["id"],
                "recorded_at": utcnow_iso(),
                "is_up": is_up,
                "status_code": status_code,
                "latency_ms": latency_ms,
                "error_message": err,
            }
        )

    post_resp = client.post(
        f"{API_BASE_URL}/api/ingest/probes/{NODE_ID}",
        headers=headers,
        json=results,
        timeout=10.0,
    )
    post_resp.raise_for_status()


def main() -> None:
    logger.info("VPSPulse Agent starting | node=%s | api=%s | interval=%ss", NODE_ID, API_BASE_URL, COLLECT_INTERVAL)
    collector = HostCollector()
    headers = {"X-Agent-Token": AGENT_TOKEN}
    last_probe_ts = 0.0

    with httpx.Client() as client:
        while True:
            loop_start = time.monotonic()
            try:
                payload = {
                    "node": collector.collect_node_info(),
                    "host_metric": collector.collect_host_metric(),
                    "containers": collector.collect_containers(),
                }
                resp = client.post(
                    f"{API_BASE_URL}/api/ingest/metrics",
                    headers=headers,
                    json=payload,
                    timeout=10.0,
                )
                resp.raise_for_status()
                logger.info(
                    "Reported metrics: cpu=%.1f%% mem=%.1f%% disk=%.1f%% containers=%d",
                    payload["host_metric"]["cpu_percent"],
                    payload["host_metric"]["mem_percent"],
                    payload["host_metric"]["disk_percent"],
                    len(payload["containers"]),
                )
            except Exception as exc:
                logger.warning("Metric ingest failed: %s", exc)

            if time.monotonic() - last_probe_ts >= PROBE_INTERVAL:
                try:
                    run_probes(client, headers)
                    last_probe_ts = time.monotonic()
                except Exception as exc:
                    logger.warning("Probe cycle failed: %s", exc)

            elapsed = time.monotonic() - loop_start
            time.sleep(max(1.0, COLLECT_INTERVAL - elapsed))


if __name__ == "__main__":
    main()
