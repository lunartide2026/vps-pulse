import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import AlertEvent, ContainerSnapshot, HostMetric, Node, ProbeResult, ProbeTarget
from app.services.alert_engine import dispatch_notification
from app.services.retention import get_postgres_storage_stats

logger = logging.getLogger("vps_pulse.daily_report")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def build_daily_report_text(db: Session) -> tuple[str, str]:
    now_utc = utcnow()
    tz = timezone(timedelta(hours=settings.daily_report_tz_offset_hours))
    now_local = now_utc.astimezone(tz)
    since_24h = now_utc - timedelta(hours=24)

    title = f"VPSPulse 每日服务器巡检报告 ({now_local.strftime('%Y-%m-%d %H:%M')})"
    lines: list[str] = []

    nodes = list(db.execute(select(Node).order_by(Node.id.asc())).scalars().all())
    if not nodes:
        lines.append("暂无已注册监控节点。")
    else:
        for node in nodes:
            latest = db.execute(
                select(HostMetric)
                .where(HostMetric.node_id == node.id)
                .order_by(HostMetric.recorded_at.desc())
                .limit(1)
            ).scalar_one_or_none()

            agg = db.execute(
                select(
                    func.avg(HostMetric.cpu_percent),
                    func.max(HostMetric.cpu_percent),
                    func.avg(HostMetric.mem_percent),
                    func.max(HostMetric.mem_percent),
                ).where(HostMetric.node_id == node.id, HostMetric.recorded_at >= since_24h)
            ).one()

            latest_ts = db.execute(
                select(func.max(ContainerSnapshot.recorded_at)).where(ContainerSnapshot.node_id == node.id)
            ).scalar_one_or_none()
            containers: list[ContainerSnapshot] = []
            if latest_ts is not None:
                containers = list(
                    db.execute(
                        select(ContainerSnapshot).where(
                            ContainerSnapshot.node_id == node.id,
                            ContainerSnapshot.recorded_at == latest_ts,
                        )
                    )
                    .scalars()
                    .all()
                )

            running_cnt = sum(1 for c in containers if c.state == "running")
            down_names = [c.container_name for c in containers if c.state != "running"]

            lines.append(f"节点: {node.id} ({node.status})")
            if latest:
                avg_cpu = float(agg[0] or latest.cpu_percent)
                max_cpu = float(agg[1] or latest.cpu_percent)
                avg_mem = float(agg[2] or latest.mem_percent)
                max_mem = float(agg[3] or latest.mem_percent)
                lines.append(
                    f"  CPU: 当前 {latest.cpu_percent:.1f}% | 24h 均 {avg_cpu:.1f}% / 峰 {max_cpu:.1f}% (Load {latest.load_1m:.2f})"
                )
                lines.append(
                    f"  内存: {latest.mem_used_mb:.0f}/{latest.mem_total_mb:.0f} MB ({latest.mem_percent:.1f}%) | 24h 均 {avg_mem:.1f}% / 峰 {max_mem:.1f}%"
                )
                lines.append(
                    f"  Swap: {latest.swap_used_mb:.0f}/{latest.swap_total_mb:.0f} MB | 磁盘: {latest.disk_used_gb:.1f}/{latest.disk_total_gb:.1f} GB ({latest.disk_percent:.1f}%)"
                )
            if containers:
                c_line = f"  Docker: {running_cnt}/{len(containers)} running"
                if down_names:
                    c_line += f" (异常: {', '.join(down_names)})"
                lines.append(c_line)

    # HTTP Probes 24h summary
    targets = list(db.execute(select(ProbeTarget).where(ProbeTarget.enabled.is_(True))).scalars().all())
    if targets:
        lines.append("HTTP 探活 (24h):")
        for t in targets:
            total = db.execute(
                select(func.count(ProbeResult.id)).where(
                    ProbeResult.target_id == t.id, ProbeResult.recorded_at >= since_24h
                )
            ).scalar_one()
            up = db.execute(
                select(func.count(ProbeResult.id)).where(
                    ProbeResult.target_id == t.id,
                    ProbeResult.recorded_at >= since_24h,
                    ProbeResult.is_up.is_(True),
                )
            ).scalar_one()
            avg_lat = db.execute(
                select(func.avg(ProbeResult.latency_ms)).where(
                    ProbeResult.target_id == t.id, ProbeResult.recorded_at >= since_24h
                )
            ).scalar_one()
            uptime_str = f"{(up / total * 100.0):.1f}%" if total else "暂无数据"
            lat_str = f"{float(avg_lat):.0f}ms" if avg_lat is not None else "-"
            lines.append(f"  - {t.name}: 可用率 {uptime_str} | 均延迟 {lat_str}")

    # 24h alerts & DB size
    alerts_24h = db.execute(
        select(func.count(AlertEvent.id)).where(AlertEvent.triggered_at >= since_24h)
    ).scalar_one()
    firing_now = db.execute(
        select(func.count(AlertEvent.id)).where(AlertEvent.status == "firing")
    ).scalar_one()
    pg_stats = get_postgres_storage_stats(db)
    total_kb = sum(t["total_kb"] for t in pg_stats)
    total_rows = sum(t["live_tuples"] for t in pg_stats)

    lines.append(f"告警汇总: 过去 24h 共 {int(alerts_24h or 0)} 条，当前活跃 {int(firing_now or 0)} 条")
    lines.append(f"PostgreSQL 时序库: 约 {total_rows} 行，总占用 {total_kb / 1024.0:.2f} MB")

    return title, "\n".join(lines)


def send_daily_report(db: Session) -> dict[str, Any]:
    title, body = build_daily_report_text(db)
    channels = dispatch_notification(title, body, severity="info")
    logger.info("Sent daily report via channels=%s", channels)
    return {"sent": True, "title": title, "channels": channels, "body": body}
