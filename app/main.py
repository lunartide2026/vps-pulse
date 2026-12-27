import asyncio
import base64
import binascii
import logging
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, PlainTextResponse
from sqlalchemy import select

from app.api import dashboard, ingest
from app.config import settings
from app.database import SessionLocal
from app.models import AlertRule, Node, ProbeTarget
from app.services.alert_engine import _handle_rule_state
from app.services.daily_report import send_daily_report
from app.services.retention import run_retention_maintenance

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("vps_pulse")

BASE_DIR = Path(__file__).resolve().parent.parent

DEFAULT_ALERT_RULES = [
    ("宿主机 CPU 过高 (>85%)", "cpu_percent", "*", 85.0, "warning", 300),
    ("宿主机内存过高 (>85%)", "mem_percent", "*", 85.0, "critical", 300),
    ("宿主机磁盘空间紧张 (>85%)", "disk_percent", "*", 85.0, "warning", 1800),
    ("Docker 容器异常退出", "container_down", "*", 1.0, "critical", 300),
    ("HTTP 服务探活失败", "probe_down", "*", 1.0, "critical", 300),
    ("监控节点失联离线", "node_offline", "*", 1.0, "critical", 300),
]


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def seed_defaults() -> None:
    with SessionLocal() as db:
        for name, mtype, ref, threshold, severity, cooldown in DEFAULT_ALERT_RULES:
            exists = db.execute(select(AlertRule).where(AlertRule.name == name)).scalar_one_or_none()
            if not exists:
                db.add(
                    AlertRule(
                        name=name,
                        metric_type=mtype,
                        target_ref=ref,
                        threshold=threshold,
                        severity=severity,
                        cooldown_seconds=cooldown,
                    )
                )
        if settings.default_probe_url.strip():
            url = settings.default_probe_url.strip()
            exists = db.execute(select(ProbeTarget).where(ProbeTarget.url == url)).scalar_one_or_none()
            if not exists:
                db.add(
                    ProbeTarget(
                        name=settings.default_probe_name.strip() or "Default HTTP Probe",
                        url=url,
                        method="GET",
                        expected_status=200,
                        timeout_ms=5000,
                        enabled=True,
                    )
                )
        db.commit()


async def node_watchdog_loop() -> None:
    while True:
        try:
            with SessionLocal() as db:
                cutoff = utcnow() - timedelta(seconds=settings.node_offline_seconds)
                nodes = list(db.execute(select(Node)).scalars().all())
                offline_rule = db.execute(
                    select(AlertRule).where(AlertRule.enabled.is_(True), AlertRule.metric_type == "node_offline").limit(1)
                ).scalar_one_or_none()
                for n in nodes:
                    is_offline = n.last_seen_at < cutoff
                    new_status = "offline" if is_offline else "online"
                    if n.status != new_status:
                        n.status = new_status
                    if offline_rule:
                        msg = (
                            f"节点 {n.id} ({n.hostname}) 超过 {settings.node_offline_seconds}s 未上报心跳，已标记为 offline"
                            if is_offline
                            else f"节点 {n.id} ({n.hostname}) 已恢复在线"
                        )
                        _handle_rule_state(db, offline_rule, n.id, is_offline, 1.0 if is_offline else 0.0, msg)
                db.commit()
        except Exception as exc:
            logger.exception("Node watchdog loop error: %s", exc)
        await asyncio.sleep(20)


async def retention_loop() -> None:
    while True:
        await asyncio.sleep(settings.retention_interval_seconds)
        try:
            with SessionLocal() as db:
                result = run_retention_maintenance(db, force_vacuum=False)
                if result["total_deleted"] > 0:
                    logger.info("Retention maintenance cleaned %d rows: %s", result["total_deleted"], result["deleted"])
        except Exception as exc:
            logger.exception("Retention loop error: %s", exc)


async def daily_report_loop() -> None:
    last_sent_date: str | None = None
    tz = timezone(timedelta(hours=settings.daily_report_tz_offset_hours))
    while True:
        try:
            if settings.daily_report_enabled and (settings.telegram_configured or settings.webhook_configured):
                now_local = utcnow().astimezone(tz)
                target_hm = settings.daily_report_time.strip()
                today_str = now_local.strftime("%Y-%m-%d")
                if now_local.strftime("%H:%M") == target_hm and last_sent_date != today_str:
                    def _run_daily() -> None:
                        with SessionLocal() as db:
                            send_daily_report(db)

                    await asyncio.to_thread(_run_daily)
                    last_sent_date = today_str
        except Exception as exc:
            logger.exception("Daily report loop error: %s", exc)
        await asyncio.sleep(30)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    try:
        seed_defaults()
    except Exception as exc:
        logger.warning("Skipping seed_defaults: %s", exc)

    watchdog_task = asyncio.create_task(node_watchdog_loop())
    retention_task = asyncio.create_task(retention_loop())
    report_task = asyncio.create_task(daily_report_loop())
    try:
        yield
    finally:
        for t in (watchdog_task, retention_task, report_task):
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass


app = FastAPI(
    title="VPSPulse - Lightweight VPS Monitoring & Alerting",
    version="0.1.0",
    lifespan=lifespan,
)


def _unauthorized_response() -> PlainTextResponse:
    return PlainTextResponse(
        "Authentication required",
        status_code=401,
        headers={"WWW-Authenticate": 'Basic realm="VPSPulse", charset="UTF-8"'},
    )


def _is_basic_auth_exempt(request: Request) -> bool:
    path = request.url.path
    if path == "/health":
        return True
    if path.startswith("/api/ingest"):
        return True
    return False


@app.middleware("http")
async def basic_auth_middleware(request: Request, call_next):
    if not settings.basic_auth_enabled or _is_basic_auth_exempt(request):
        return await call_next(request)

    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Basic "):
        return _unauthorized_response()

    encoded = auth_header[6:].strip()
    try:
        decoded = base64.b64decode(encoded).decode("utf-8")
        username, password = decoded.split(":", 1)
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return _unauthorized_response()

    user_ok = secrets.compare_digest(username.encode("utf-8"), settings.admin_username.encode("utf-8"))
    pass_ok = secrets.compare_digest(password.encode("utf-8"), settings.admin_password.encode("utf-8"))
    if not (user_ok and pass_ok):
        return _unauthorized_response()

    return await call_next(request)


app.include_router(ingest.router)
app.include_router(dashboard.router)


@app.get("/health")
def health() -> dict[str, str | bool | int]:
    return {
        "status": "ok",
        "auth_enabled": settings.basic_auth_enabled,
        "retention_days": settings.retention_days,
        "telegram_enabled": settings.telegram_configured,
        "webhook_enabled": settings.webhook_configured,
        "daily_report_ai_enabled": settings.daily_report_ai_configured,
    }


@app.get("/")
def index() -> FileResponse:
    return FileResponse(BASE_DIR / "web" / "index.html")
