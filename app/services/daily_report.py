import logging
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import AlertEvent, ContainerSnapshot, HostMetric, Node, ProbeResult, ProbeTarget
from app.services.alert_engine import dispatch_notification
from app.services.retention import get_postgres_storage_stats

logger = logging.getLogger("vps_pulse.daily_report")

DEFAULT_DAILY_REPORT_AI_PROMPT = (
    "你是资深 Linux 与容器基础设施运维助手。请根据提供的 VPSPulse 过去 24 小时原始服务器巡检数据，"
    "整理一份清晰、简洁、可直接阅读的中文每日运维日报。\n"
    "要求：\n"
    "1. 开头先用 1 句话给出整体健康结论（正常 / 需关注 / 存在异常）；若有异常节点、容器、探活或告警，放在最前面标明原因和简短排查建议。\n"
    "2. 逐节点提炼关键指标（CPU 均值/峰值、内存与 Swap、磁盘、Docker 容器状态），严格保留准确数字，禁止编造未提供的数据。\n"
    "3. 简明汇总 HTTP 探活可用率、24 小时告警数以及 PostgreSQL 存储体积。\n"
    "4. 仅输出干净的纯文本（用于飞书/企微纯文本推送），禁止使用 Markdown 粗体(**)、标题(#)、代码块或表格语法，"
    "使用简洁分段和短横线列表，总字数控制在 400 字以内。"
)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _resolve_chat_completions_url(base_url: str) -> str:
    cleaned = base_url.strip().rstrip("/")
    if cleaned.endswith("/chat/completions"):
        return cleaned
    return f"{cleaned}/chat/completions"


def _extract_message_text(payload: dict[str, Any]) -> str:
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    message = choices[0].get("message") if isinstance(choices[0], dict) else None
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "".join(parts).strip()
    return ""


def summarize_daily_report_with_ai(title: str, raw_body: str) -> tuple[str, bool, str | None]:
    """Optionally polish the daily report via an OpenAI-compatible LLM. Falls back to raw_body on error."""
    if not settings.daily_report_ai_configured:
        return raw_body, False, None

    url = _resolve_chat_completions_url(settings.llm_api_base_url)
    system_prompt = settings.daily_report_ai_system_prompt.strip() or DEFAULT_DAILY_REPORT_AI_PROMPT
    user_prompt = f"报告标题：{title}\n\n原始巡检数据：\n{raw_body}"

    try:
        resp = httpx.post(
            url,
            headers={
                "Authorization": f"Bearer {settings.llm_api_key.strip()}",
                "Content-Type": "application/json",
            },
            json={
                "model": settings.llm_model.strip(),
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "temperature": 0.3,
                "max_tokens": 900,
            },
            timeout=settings.llm_timeout_seconds,
        )
        if not resp.is_success:
            reason = f"HTTP {resp.status_code}: {resp.text[:160]}"
            logger.warning("Daily report AI summary failed (%s); falling back to raw report", reason)
            return raw_body, False, reason

        summary = _extract_message_text(resp.json())
        if not summary:
            reason = "empty LLM response content"
            logger.warning("Daily report AI summary returned empty content; falling back to raw report")
            return raw_body, False, reason

        return summary, True, None
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"
        logger.warning("Daily report AI summary error (%s); falling back to raw report", reason)
        return raw_body, False, reason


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
    title, raw_body = build_daily_report_text(db)
    final_body, ai_used, fallback_reason = summarize_daily_report_with_ai(title, raw_body)
    channels = dispatch_notification(title, final_body, severity="info")
    logger.info("Sent daily report via channels=%s (ai_summarized=%s)", channels, ai_used)
    return {
        "sent": True,
        "title": title,
        "channels": channels,
        "body": final_body,
        "raw_body": raw_body,
        "ai_summarized": ai_used,
        "ai_model": settings.llm_model.strip() if ai_used else None,
        "ai_fallback_reason": fallback_reason,
    }
