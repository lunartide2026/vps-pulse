from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models import AlertEvent, AlertRule, ContainerSnapshot, HostMetric, Node, ProbeResult, ProbeTarget
from app.schemas import (
    AlertEventRead,
    AlertRuleCreate,
    AlertRuleRead,
    AlertRuleUpdate,
    ContainerRead,
    HostMetricRead,
    NodeRead,
    ProbeTargetCreate,
    ProbeTargetRead,
)
from app.services.alert_engine import send_test_alert
from app.services.daily_report import send_daily_report
from app.services.retention import get_postgres_storage_stats, run_retention_maintenance

router = APIRouter(prefix="/api", tags=["dashboard"])


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


@router.get("/overview")
def get_overview(node_id: str | None = Query(default=None), db: Session = Depends(get_db)) -> dict[str, Any]:
    nodes = list(db.execute(select(Node).order_by(Node.last_seen_at.desc())).scalars().all())
    active_node = None
    if node_id:
        active_node = next((n for n in nodes if n.id == node_id), None)
    if active_node is None and nodes:
        active_node = nodes[0]

    latest_metric = None
    latest_containers: list[ContainerSnapshot] = []
    if active_node:
        latest_metric = db.execute(
            select(HostMetric)
            .where(HostMetric.node_id == active_node.id)
            .order_by(HostMetric.recorded_at.desc())
            .limit(1)
        ).scalar_one_or_none()

        latest_ts = db.execute(
            select(func.max(ContainerSnapshot.recorded_at)).where(ContainerSnapshot.node_id == active_node.id)
        ).scalar_one_or_none()
        if latest_ts is not None:
            latest_containers = list(
                db.execute(
                    select(ContainerSnapshot)
                    .where(
                        ContainerSnapshot.node_id == active_node.id,
                        ContainerSnapshot.recorded_at == latest_ts,
                    )
                    .order_by(ContainerSnapshot.container_name.asc())
                )
                .scalars()
                .all()
            )

    firing_alerts = db.execute(
        select(func.count(AlertEvent.id)).where(AlertEvent.status == "firing")
    ).scalar_one()

    return {
        "nodes": [NodeRead.model_validate(n).model_dump() for n in nodes],
        "active_node": NodeRead.model_validate(active_node).model_dump() if active_node else None,
        "latest_metric": HostMetricRead.model_validate(latest_metric).model_dump() if latest_metric else None,
        "containers": [ContainerRead.model_validate(c).model_dump() for c in latest_containers],
        "firing_alerts": int(firing_alerts or 0),
        "channels": {
            "telegram": settings.telegram_configured,
            "webhook": settings.webhook_configured,
        },
    }


@router.get("/metrics/series")
def get_metric_series(
    node_id: str = Query(...),
    hours: int = Query(default=6, ge=1, le=168),
    max_points: int = Query(default=120, ge=20, le=500),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    since = utcnow() - timedelta(hours=hours)
    rows = list(
        db.execute(
            select(HostMetric)
            .where(HostMetric.node_id == node_id, HostMetric.recorded_at >= since)
            .order_by(HostMetric.recorded_at.asc())
        )
        .scalars()
        .all()
    )
    # Uniformly downsample if rows exceed max_points to keep chart snappy
    if len(rows) > max_points:
        step = len(rows) / max_points
        rows = [rows[int(i * step)] for i in range(max_points - 1)] + [rows[-1]]

    return [HostMetricRead.model_validate(r).model_dump() for r in rows]


@router.get("/probes")
def list_probes_with_status(db: Session = Depends(get_db)) -> list[dict[str, Any]]:
    targets = list(db.execute(select(ProbeTarget).order_by(ProbeTarget.created_at.desc())).scalars().all())
    since_24h = utcnow() - timedelta(hours=24)
    items: list[dict[str, Any]] = []

    for t in targets:
        latest = db.execute(
            select(ProbeResult)
            .where(ProbeResult.target_id == t.id)
            .order_by(ProbeResult.recorded_at.desc())
            .limit(1)
        ).scalar_one_or_none()

        total_24h = db.execute(
            select(func.count(ProbeResult.id)).where(
                ProbeResult.target_id == t.id, ProbeResult.recorded_at >= since_24h
            )
        ).scalar_one()
        up_24h = db.execute(
            select(func.count(ProbeResult.id)).where(
                ProbeResult.target_id == t.id,
                ProbeResult.recorded_at >= since_24h,
                ProbeResult.is_up.is_(True),
            )
        ).scalar_one()

        uptime_pct = round((up_24h / total_24h) * 100.0, 2) if total_24h else None
        items.append(
            {
                **ProbeTargetRead.model_validate(t).model_dump(),
                "latest": {
                    "is_up": latest.is_up,
                    "status_code": latest.status_code,
                    "latency_ms": round(latest.latency_ms, 1),
                    "error_message": latest.error_message,
                    "recorded_at": latest.recorded_at.isoformat(),
                }
                if latest
                else None,
                "uptime_24h_percent": uptime_pct,
                "checks_24h": int(total_24h or 0),
            }
        )
    return items


@router.post("/probes", response_model=ProbeTargetRead, status_code=status.HTTP_201_CREATED)
def create_probe(payload: ProbeTargetCreate, db: Session = Depends(get_db)) -> ProbeTarget:
    exists = db.execute(select(ProbeTarget).where(ProbeTarget.url == payload.url.strip())).scalar_one_or_none()
    if exists:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Probe URL already exists")
    target = ProbeTarget(
        name=payload.name.strip(),
        url=payload.url.strip(),
        method=payload.method.upper(),
        expected_status=payload.expected_status,
        timeout_ms=payload.timeout_ms,
        enabled=payload.enabled,
    )
    db.add(target)
    db.commit()
    db.refresh(target)
    return target


@router.delete("/probes/{target_id}")
def delete_probe(target_id: UUID, db: Session = Depends(get_db)) -> dict[str, bool]:
    target = db.get(ProbeTarget, target_id)
    if not target:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Probe target not found")
    db.delete(target)
    db.commit()
    return {"deleted": True}


@router.get("/alerts/rules", response_model=list[AlertRuleRead])
def list_alert_rules(db: Session = Depends(get_db)) -> list[AlertRule]:
    return list(db.execute(select(AlertRule).order_by(AlertRule.created_at.asc())).scalars().all())


@router.post("/alerts/rules", response_model=AlertRuleRead, status_code=status.HTTP_201_CREATED)
def create_alert_rule(payload: AlertRuleCreate, db: Session = Depends(get_db)) -> AlertRule:
    rule = AlertRule(
        name=payload.name.strip(),
        metric_type=payload.metric_type,
        target_ref=payload.target_ref.strip() or "*",
        threshold=payload.threshold,
        severity=payload.severity,
        cooldown_seconds=payload.cooldown_seconds,
        enabled=payload.enabled,
    )
    db.add(rule)
    db.commit()
    db.refresh(rule)
    return rule


@router.patch("/alerts/rules/{rule_id}", response_model=AlertRuleRead)
def update_alert_rule(rule_id: UUID, payload: AlertRuleUpdate, db: Session = Depends(get_db)) -> AlertRule:
    rule = db.get(AlertRule, rule_id)
    if not rule:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Alert rule not found")
    if payload.threshold is not None:
        rule.threshold = payload.threshold
    if payload.cooldown_seconds is not None:
        rule.cooldown_seconds = payload.cooldown_seconds
    if payload.enabled is not None:
        rule.enabled = payload.enabled
    if payload.severity is not None:
        rule.severity = payload.severity
    db.commit()
    db.refresh(rule)
    return rule


@router.get("/alerts/events", response_model=list[AlertEventRead])
def list_alert_events(limit: int = Query(default=30, ge=1, le=200), db: Session = Depends(get_db)) -> list[AlertEvent]:
    return list(
        db.execute(select(AlertEvent).order_by(AlertEvent.triggered_at.desc()).limit(limit)).scalars().all()
    )


@router.post("/alerts/test", response_model=AlertEventRead)
def trigger_test_alert(db: Session = Depends(get_db)) -> AlertEvent:
    return send_test_alert(db)


@router.post("/reports/daily/send")
def trigger_daily_report(db: Session = Depends(get_db)) -> dict[str, Any]:
    return send_daily_report(db)


@router.get("/maintenance/storage")
def get_storage_diagnostics(db: Session = Depends(get_db)) -> dict[str, Any]:
    return {
        "retention_days": settings.retention_days,
        "tables": get_postgres_storage_stats(db),
    }


@router.post("/maintenance/run")
def trigger_maintenance(
    force_vacuum: bool = Query(default=True),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return run_retention_maintenance(db, force_vacuum=force_vacuum)
