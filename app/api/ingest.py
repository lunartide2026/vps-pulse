import secrets
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Header, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models import ContainerSnapshot, HostMetric, Node, ProbeResult, ProbeTarget
from app.schemas import IngestBatchIn, ProbeResultIn, ProbeTargetRead
from app.services.alert_engine import evaluate_host_and_containers, evaluate_probe_result

router = APIRouter(prefix="/api/ingest", tags=["ingest"])


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def verify_agent_token(x_agent_token: str | None = Header(default=None)) -> None:
    if not x_agent_token or not secrets.compare_digest(x_agent_token, settings.agent_token):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid agent token")


@router.post("/metrics", dependencies=[Depends(verify_agent_token)])
def ingest_metrics(payload: IngestBatchIn, db: Session = Depends(get_db)) -> dict[str, int | str]:
    now = payload.host_metric.recorded_at or utcnow()

    node = db.get(Node, payload.node.id)
    if node:
        node.hostname = payload.node.hostname
        node.os_info = payload.node.os_info
        node.cpu_cores = payload.node.cpu_cores
        node.total_memory_mb = payload.node.total_memory_mb
        node.status = "online"
        node.last_seen_at = now
    else:
        node = Node(
            id=payload.node.id,
            hostname=payload.node.hostname,
            os_info=payload.node.os_info,
            cpu_cores=payload.node.cpu_cores,
            total_memory_mb=payload.node.total_memory_mb,
            status="online",
            last_seen_at=now,
        )
        db.add(node)
        db.flush()

    metric = HostMetric(
        node_id=node.id,
        recorded_at=now,
        cpu_percent=payload.host_metric.cpu_percent,
        load_1m=payload.host_metric.load_1m,
        mem_used_mb=payload.host_metric.mem_used_mb,
        mem_total_mb=payload.host_metric.mem_total_mb,
        mem_percent=payload.host_metric.mem_percent,
        swap_used_mb=payload.host_metric.swap_used_mb,
        swap_total_mb=payload.host_metric.swap_total_mb,
        disk_used_gb=payload.host_metric.disk_used_gb,
        disk_total_gb=payload.host_metric.disk_total_gb,
        disk_percent=payload.host_metric.disk_percent,
        net_rx_kbps=payload.host_metric.net_rx_kbps,
        net_tx_kbps=payload.host_metric.net_tx_kbps,
    )
    db.add(metric)

    container_rows: list[ContainerSnapshot] = []
    for c in payload.containers:
        row = ContainerSnapshot(
            node_id=node.id,
            recorded_at=now,
            container_id=c.container_id[:64],
            container_name=c.container_name[:160],
            image=c.image[:200],
            state=c.state[:32],
            status_text=c.status_text[:160],
            cpu_percent=c.cpu_percent,
            mem_used_mb=c.mem_used_mb,
            mem_limit_mb=c.mem_limit_mb,
        )
        db.add(row)
        container_rows.append(row)

    db.flush()
    alert_events = evaluate_host_and_containers(db, node.id, metric, container_rows)
    db.commit()

    return {
        "status": "ok",
        "node_id": node.id,
        "containers_recorded": len(container_rows),
        "alerts_emitted": len(alert_events),
    }


@router.get("/probes", response_model=list[ProbeTargetRead], dependencies=[Depends(verify_agent_token)])
def list_enabled_probes(db: Session = Depends(get_db)) -> list[ProbeTarget]:
    return list(
        db.execute(select(ProbeTarget).where(ProbeTarget.enabled.is_(True)).order_by(ProbeTarget.created_at.asc()))
        .scalars()
        .all()
    )


@router.post("/probes/{node_id}", dependencies=[Depends(verify_agent_token)])
def ingest_probe_results(
    node_id: str,
    results: list[ProbeResultIn],
    db: Session = Depends(get_db),
) -> dict[str, int | str]:
    recorded = 0
    alerts_emitted = 0
    for item in results:
        target = db.get(ProbeTarget, item.target_id)
        if not target:
            continue
        row = ProbeResult(
            target_id=target.id,
            node_id=node_id,
            recorded_at=item.recorded_at or utcnow(),
            is_up=item.is_up,
            status_code=item.status_code,
            latency_ms=item.latency_ms,
            error_message=item.error_message,
        )
        db.add(row)
        db.flush()
        recorded += 1
        events = evaluate_probe_result(db, target, row)
        alerts_emitted += len(events)

    db.commit()
    return {"status": "ok", "recorded": recorded, "alerts_emitted": alerts_emitted}
