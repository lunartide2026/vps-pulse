import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Node(Base):
    __tablename__ = "nodes"
    __table_args__ = (
        CheckConstraint("status IN ('online', 'offline')", name="ck_nodes_status"),
    )

    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    hostname: Mapped[str] = mapped_column(String(120), nullable=False)
    os_info: Mapped[str] = mapped_column(String(160), nullable=False, default="Linux")
    cpu_cores: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    total_memory_mb: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="online")
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class HostMetric(Base):
    __tablename__ = "host_metrics"
    __table_args__ = (
        Index("idx_host_metrics_node_time", "node_id", "recorded_at"),
        Index("idx_host_metrics_recorded_brin", "recorded_at", postgresql_using="brin"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(String(80), ForeignKey("nodes.id", ondelete="CASCADE"), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    cpu_percent: Mapped[float] = mapped_column(Float, nullable=False)
    load_1m: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    mem_used_mb: Mapped[float] = mapped_column(Float, nullable=False)
    mem_total_mb: Mapped[float] = mapped_column(Float, nullable=False)
    mem_percent: Mapped[float] = mapped_column(Float, nullable=False)
    swap_used_mb: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    swap_total_mb: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    disk_used_gb: Mapped[float] = mapped_column(Float, nullable=False)
    disk_total_gb: Mapped[float] = mapped_column(Float, nullable=False)
    disk_percent: Mapped[float] = mapped_column(Float, nullable=False)
    net_rx_kbps: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    net_tx_kbps: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)


class ContainerSnapshot(Base):
    __tablename__ = "container_snapshots"
    __table_args__ = (
        Index("idx_container_node_time", "node_id", "recorded_at"),
        Index("idx_container_recorded_brin", "recorded_at", postgresql_using="brin"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(String(80), ForeignKey("nodes.id", ondelete="CASCADE"), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    container_id: Mapped[str] = mapped_column(String(64), nullable=False)
    container_name: Mapped[str] = mapped_column(String(160), nullable=False)
    image: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="unknown")
    status_text: Mapped[str] = mapped_column(String(160), nullable=False, default="")
    cpu_percent: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    mem_used_mb: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    mem_limit_mb: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)


class ProbeTarget(Base):
    __tablename__ = "probe_targets"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    url: Mapped[str] = mapped_column(String(500), nullable=False, unique=True)
    method: Mapped[str] = mapped_column(String(16), nullable=False, default="GET")
    expected_status: Mapped[int] = mapped_column(Integer, nullable=False, default=200)
    timeout_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=5000)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class ProbeResult(Base):
    __tablename__ = "probe_results"
    __table_args__ = (
        Index("idx_probe_results_target_time", "target_id", "recorded_at"),
        Index("idx_probe_results_recorded_brin", "recorded_at", postgresql_using="brin"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    target_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("probe_targets.id", ondelete="CASCADE"), nullable=False
    )
    node_id: Mapped[str] = mapped_column(String(80), nullable=False, default="web01")
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    is_up: Mapped[bool] = mapped_column(Boolean, nullable=False)
    status_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    latency_ms: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)


class AlertRule(Base):
    __tablename__ = "alert_rules"
    __table_args__ = (
        CheckConstraint(
            "metric_type IN ('cpu_percent', 'mem_percent', 'disk_percent', 'container_down', 'probe_down', 'node_offline')",
            name="ck_alert_rules_metric_type",
        ),
        CheckConstraint("severity IN ('info', 'warning', 'critical')", name="ck_alert_rules_severity"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(140), nullable=False, unique=True)
    metric_type: Mapped[str] = mapped_column(String(40), nullable=False)
    target_ref: Mapped[str] = mapped_column(String(160), nullable=False, default="*")
    threshold: Mapped[float] = mapped_column(Float, nullable=False, default=85.0)
    severity: Mapped[str] = mapped_column(String(20), nullable=False, default="warning")
    cooldown_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=300)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    last_triggered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class AlertEvent(Base):
    __tablename__ = "alert_events"
    __table_args__ = (
        CheckConstraint("status IN ('firing', 'resolved')", name="ck_alert_events_status"),
        Index("idx_alert_events_rule_status", "rule_id", "status"),
        Index("idx_alert_events_triggered", "triggered_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    rule_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("alert_rules.id", ondelete="SET NULL"), nullable=True
    )
    node_id: Mapped[str] = mapped_column(String(80), nullable=False, default="system")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="firing")
    severity: Mapped[str] = mapped_column(String(20), nullable=False, default="warning")
    metric_value: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    notified_channels: Mapped[list[Any]] = mapped_column(JSONB, nullable=False, default=list)
    triggered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
