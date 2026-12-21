import logging
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import AlertEvent, AlertRule, ContainerSnapshot, HostMetric, ProbeResult, ProbeTarget

logger = logging.getLogger("vps_pulse.alert_engine")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _detect_webhook_type(url: str) -> str:
    mode = settings.webhook_type.strip().lower()
    if mode != "auto":
        return mode
    lower = url.lower()
    if "feishu.cn" in lower or "larksuite.com" in lower:
        return "feishu"
    if "qyapi.weixin.qq.com" in lower:
        return "wecom"
    if "oapi.dingtalk.com" in lower:
        return "dingtalk"
    return "generic"


def dispatch_notification(title: str, body: str, severity: str = "warning") -> list[str]:
    """Send alert notification to configured channels (Telegram / Webhook). Always records 'dashboard'."""
    channels: list[str] = ["dashboard"]
    text_msg = f"[{severity.upper()}] {title}\n{body}"

    if settings.telegram_configured:
        url = f"https://api.telegram.org/bot{settings.telegram_bot_token.strip()}/sendMessage"
        try:
            resp = httpx.post(
                url,
                json={"chat_id": settings.telegram_chat_id.strip(), "text": text_msg},
                timeout=6.0,
            )
            if resp.is_success:
                channels.append("telegram")
            else:
                logger.warning("Telegram notification failed (%s): %s", resp.status_code, resp.text[:200])
        except Exception as exc:
            logger.warning("Telegram notification error: %s", exc)

    if settings.webhook_configured:
        url = settings.webhook_url.strip()
        wtype = _detect_webhook_type(url)
        if wtype == "feishu":
            payload: dict[str, Any] = {"msg_type": "text", "content": {"text": text_msg}}
        elif wtype in ("wecom", "dingtalk"):
            payload = {"msgtype": "text", "text": {"content": text_msg}}
        else:
            payload = {"title": title, "severity": severity, "message": body, "timestamp": utcnow().isoformat()}

        try:
            resp = httpx.post(url, json=payload, timeout=6.0)
            if resp.is_success:
                channels.append(f"webhook:{wtype}")
            else:
                logger.warning("Webhook notification failed (%s): %s", resp.status_code, resp.text[:200])
        except Exception as exc:
            logger.warning("Webhook notification error: %s", exc)

    return channels


def _handle_rule_state(
    db: Session,
    rule: AlertRule,
    node_id: str,
    breached: bool,
    metric_value: float,
    message: str,
) -> AlertEvent | None:
    now = utcnow()
    active_event = db.execute(
        select(AlertEvent)
        .where(
            AlertEvent.rule_id == rule.id,
            AlertEvent.node_id == node_id,
            AlertEvent.status == "firing",
        )
        .order_by(AlertEvent.triggered_at.desc())
        .limit(1)
    ).scalar_one_or_none()

    if breached:
        if active_event is not None:
            # Already firing; respect cooldown before re-notifying
            if rule.last_triggered_at and (now - rule.last_triggered_at) < timedelta(seconds=rule.cooldown_seconds):
                return None
            rule.last_triggered_at = now
            channels = dispatch_notification(f"VPSPulse 持续告警: {rule.name}", message, severity=rule.severity)
            active_event.metric_value = metric_value
            active_event.message = message
            active_event.notified_channels = channels
            db.flush()
            return active_event

        if rule.last_triggered_at and (now - rule.last_triggered_at) < timedelta(seconds=rule.cooldown_seconds):
            return None

        channels = dispatch_notification(f"VPSPulse 告警触发: {rule.name}", message, severity=rule.severity)
        event = AlertEvent(
            rule_id=rule.id,
            node_id=node_id,
            status="firing",
            severity=rule.severity,
            metric_value=metric_value,
            message=message,
            notified_channels=channels,
            triggered_at=now,
        )
        rule.last_triggered_at = now
        db.add(event)
        db.flush()
        return event

    # Recovered
    if active_event is not None:
        active_event.status = "resolved"
        active_event.resolved_at = now
        recovery_msg = f"已恢复正常（当前值: {metric_value:.1f}） | 原告警: {active_event.message}"
        dispatch_notification(f"VPSPulse 告警恢复: {rule.name}", recovery_msg, severity="info")
        db.flush()
        return active_event

    return None


def evaluate_host_and_containers(
    db: Session,
    node_id: str,
    metric: HostMetric,
    containers: list[ContainerSnapshot],
) -> list[AlertEvent]:
    rules = list(db.execute(select(AlertRule).where(AlertRule.enabled.is_(True))).scalars().all())
    events: list[AlertEvent] = []

    for rule in rules:
        if rule.target_ref not in ("*", node_id) and rule.metric_type in ("cpu_percent", "mem_percent", "disk_percent"):
            continue

        if rule.metric_type == "cpu_percent":
            breached = metric.cpu_percent >= rule.threshold
            msg = f"节点 {node_id} CPU 使用率 {metric.cpu_percent:.1f}% >= 阈值 {rule.threshold:.1f}%"
            ev = _handle_rule_state(db, rule, node_id, breached, metric.cpu_percent, msg)
            if ev:
                events.append(ev)

        elif rule.metric_type == "mem_percent":
            breached = metric.mem_percent >= rule.threshold
            msg = (
                f"节点 {node_id} 内存使用率 {metric.mem_percent:.1f}% "
                f"({metric.mem_used_mb:.0f}/{metric.mem_total_mb:.0f} MB) >= 阈值 {rule.threshold:.1f}%"
            )
            ev = _handle_rule_state(db, rule, node_id, breached, metric.mem_percent, msg)
            if ev:
                events.append(ev)

        elif rule.metric_type == "disk_percent":
            breached = metric.disk_percent >= rule.threshold
            msg = (
                f"节点 {node_id} 磁盘使用率 {metric.disk_percent:.1f}% "
                f"({metric.disk_used_gb:.1f}/{metric.disk_total_gb:.1f} GB) >= 阈值 {rule.threshold:.1f}%"
            )
            ev = _handle_rule_state(db, rule, node_id, breached, metric.disk_percent, msg)
            if ev:
                events.append(ev)

        elif rule.metric_type == "container_down" and containers:
            down_containers = [
                c.container_name
                for c in containers
                if c.state != "running" and (rule.target_ref == "*" or rule.target_ref in c.container_name)
            ]
            breached = len(down_containers) > 0
            msg = (
                f"节点 {node_id} 检测到非运行状态容器: {', '.join(down_containers)}"
                if breached
                else f"节点 {node_id} 所有监控容器已恢复 running"
            )
            ev = _handle_rule_state(db, rule, node_id, breached, float(len(down_containers)), msg)
            if ev:
                events.append(ev)

    return events


def evaluate_probe_result(
    db: Session,
    target: ProbeTarget,
    result: ProbeResult,
) -> list[AlertEvent]:
    rules = list(
        db.execute(
            select(AlertRule).where(AlertRule.enabled.is_(True), AlertRule.metric_type == "probe_down")
        ).scalars().all()
    )
    events: list[AlertEvent] = []
    for rule in rules:
        if rule.target_ref not in ("*", target.name, target.url, str(target.id)):
            continue
        breached = not result.is_up
        msg = (
            f"HTTP 探活失败 [{target.name}] ({target.url}) status={result.status_code} err={result.error_message or 'N/A'}"
            if breached
            else f"HTTP 探活恢复 [{target.name}] ({target.url}) latency={result.latency_ms:.0f}ms"
        )
        ev = _handle_rule_state(db, rule, result.node_id, breached, result.latency_ms, msg)
        if ev:
            events.append(ev)
    return events


def send_test_alert(db: Session, node_id: str = "system") -> AlertEvent:
    now = utcnow()
    msg = "这是一条手动触发的 VPSPulse 测试告警，用于验证通知渠道与告警流水是否畅通。"
    channels = dispatch_notification("VPSPulse 测试告警", msg, severity="info")
    event = AlertEvent(
        rule_id=None,
        node_id=node_id,
        status="resolved",
        severity="info",
        metric_value=0.0,
        message=msg,
        notified_channels=channels,
        triggered_at=now,
        resolved_at=now,
    )
    db.add(event)
    db.commit()
    db.refresh(event)
    return event
