from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class NodeInfoIn(BaseModel):
    id: str = Field(..., min_length=1, max_length=80)
    hostname: str = Field(..., min_length=1, max_length=120)
    os_info: str = "Linux"
    cpu_cores: int = 1
    total_memory_mb: float = 0.0


class HostMetricIn(BaseModel):
    recorded_at: datetime | None = None
    cpu_percent: float
    load_1m: float = 0.0
    mem_used_mb: float
    mem_total_mb: float
    mem_percent: float
    swap_used_mb: float = 0.0
    swap_total_mb: float = 0.0
    disk_used_gb: float
    disk_total_gb: float
    disk_percent: float
    net_rx_kbps: float = 0.0
    net_tx_kbps: float = 0.0


class ContainerSnapshotIn(BaseModel):
    container_id: str
    container_name: str
    image: str = ""
    state: str = "unknown"
    status_text: str = ""
    cpu_percent: float = 0.0
    mem_used_mb: float = 0.0
    mem_limit_mb: float = 0.0


class ProbeResultIn(BaseModel):
    target_id: UUID
    recorded_at: datetime | None = None
    is_up: bool
    status_code: int | None = None
    latency_ms: float = 0.0
    error_message: str | None = None


class IngestBatchIn(BaseModel):
    node: NodeInfoIn
    host_metric: HostMetricIn
    containers: list[ContainerSnapshotIn] = Field(default_factory=list)


class NodeRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    hostname: str
    os_info: str
    cpu_cores: int
    total_memory_mb: float
    status: str
    last_seen_at: datetime


class HostMetricRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    recorded_at: datetime
    cpu_percent: float
    load_1m: float
    mem_used_mb: float
    mem_total_mb: float
    mem_percent: float
    swap_used_mb: float
    swap_total_mb: float
    disk_used_gb: float
    disk_total_gb: float
    disk_percent: float
    net_rx_kbps: float
    net_tx_kbps: float


class ContainerRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    container_id: str
    container_name: str
    image: str
    state: str
    status_text: str
    cpu_percent: float
    mem_used_mb: float
    mem_limit_mb: float
    recorded_at: datetime


class ProbeTargetCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    url: str = Field(..., min_length=4, max_length=500)
    method: str = "GET"
    expected_status: int = 200
    timeout_ms: int = Field(default=5000, ge=500, le=30000)
    enabled: bool = True


class ProbeTargetRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    url: str
    method: str
    expected_status: int
    timeout_ms: int
    enabled: bool
    created_at: datetime


class AlertRuleCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=140)
    metric_type: str
    target_ref: str = "*"
    threshold: float = 85.0
    severity: str = "warning"
    cooldown_seconds: int = Field(default=300, ge=10, le=86400)
    enabled: bool = True


class AlertRuleUpdate(BaseModel):
    threshold: float | None = None
    cooldown_seconds: int | None = Field(default=None, ge=10, le=86400)
    enabled: bool | None = None
    severity: str | None = None


class AlertRuleRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    metric_type: str
    target_ref: str
    threshold: float
    severity: str
    cooldown_seconds: int
    enabled: bool
    last_triggered_at: datetime | None


class AlertEventRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    rule_id: UUID | None
    node_id: str
    status: str
    severity: str
    metric_value: float
    message: str
    notified_channels: list[Any]
    triggered_at: datetime
    resolved_at: datetime | None
