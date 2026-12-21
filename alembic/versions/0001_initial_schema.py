"""initial time-series and alerting schema

Revision ID: 0001_initial
Revises:
Create Date: 2026-12-21
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "nodes",
        sa.Column("id", sa.String(length=80), primary_key=True),
        sa.Column("hostname", sa.String(length=120), nullable=False),
        sa.Column("os_info", sa.String(length=160), nullable=False, server_default="Linux"),
        sa.Column("cpu_cores", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("total_memory_mb", sa.Float(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="online"),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("NOW()")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("NOW()")),
        sa.CheckConstraint("status IN ('online', 'offline')", name="ck_nodes_status"),
    )

    op.create_table(
        "host_metrics",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("node_id", sa.String(length=80), sa.ForeignKey("nodes.id", ondelete="CASCADE"), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("NOW()")),
        sa.Column("cpu_percent", sa.Float(), nullable=False),
        sa.Column("load_1m", sa.Float(), nullable=False, server_default="0"),
        sa.Column("mem_used_mb", sa.Float(), nullable=False),
        sa.Column("mem_total_mb", sa.Float(), nullable=False),
        sa.Column("mem_percent", sa.Float(), nullable=False),
        sa.Column("swap_used_mb", sa.Float(), nullable=False, server_default="0"),
        sa.Column("swap_total_mb", sa.Float(), nullable=False, server_default="0"),
        sa.Column("disk_used_gb", sa.Float(), nullable=False),
        sa.Column("disk_total_gb", sa.Float(), nullable=False),
        sa.Column("disk_percent", sa.Float(), nullable=False),
        sa.Column("net_rx_kbps", sa.Float(), nullable=False, server_default="0"),
        sa.Column("net_tx_kbps", sa.Float(), nullable=False, server_default="0"),
    )
    op.create_index("idx_host_metrics_node_time", "host_metrics", ["node_id", sa.text("recorded_at DESC")])
    op.create_index("idx_host_metrics_recorded_brin", "host_metrics", ["recorded_at"], postgresql_using="brin")

    op.create_table(
        "container_snapshots",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("node_id", sa.String(length=80), sa.ForeignKey("nodes.id", ondelete="CASCADE"), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("NOW()")),
        sa.Column("container_id", sa.String(length=64), nullable=False),
        sa.Column("container_name", sa.String(length=160), nullable=False),
        sa.Column("image", sa.String(length=200), nullable=False, server_default=""),
        sa.Column("state", sa.String(length=32), nullable=False, server_default="unknown"),
        sa.Column("status_text", sa.String(length=160), nullable=False, server_default=""),
        sa.Column("cpu_percent", sa.Float(), nullable=False, server_default="0"),
        sa.Column("mem_used_mb", sa.Float(), nullable=False, server_default="0"),
        sa.Column("mem_limit_mb", sa.Float(), nullable=False, server_default="0"),
    )
    op.create_index("idx_container_node_time", "container_snapshots", ["node_id", sa.text("recorded_at DESC")])
    op.create_index("idx_container_recorded_brin", "container_snapshots", ["recorded_at"], postgresql_using="brin")

    op.create_table(
        "probe_targets",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("url", sa.String(length=500), nullable=False, unique=True),
        sa.Column("method", sa.String(length=16), nullable=False, server_default="GET"),
        sa.Column("expected_status", sa.Integer(), nullable=False, server_default="200"),
        sa.Column("timeout_ms", sa.Integer(), nullable=False, server_default="5000"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("NOW()")),
    )

    op.create_table(
        "probe_results",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "target_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("probe_targets.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("node_id", sa.String(length=80), nullable=False, server_default="web01"),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("NOW()")),
        sa.Column("is_up", sa.Boolean(), nullable=False),
        sa.Column("status_code", sa.Integer(), nullable=True),
        sa.Column("latency_ms", sa.Float(), nullable=False, server_default="0"),
        sa.Column("error_message", sa.Text(), nullable=True),
    )
    op.create_index("idx_probe_results_target_time", "probe_results", ["target_id", sa.text("recorded_at DESC")])
    op.create_index("idx_probe_results_recorded_brin", "probe_results", ["recorded_at"], postgresql_using="brin")

    op.create_table(
        "alert_rules",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.String(length=140), nullable=False, unique=True),
        sa.Column("metric_type", sa.String(length=40), nullable=False),
        sa.Column("target_ref", sa.String(length=160), nullable=False, server_default="*"),
        sa.Column("threshold", sa.Float(), nullable=False, server_default="85"),
        sa.Column("severity", sa.String(length=20), nullable=False, server_default="warning"),
        sa.Column("cooldown_seconds", sa.Integer(), nullable=False, server_default="300"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("last_triggered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("NOW()")),
        sa.CheckConstraint(
            "metric_type IN ('cpu_percent', 'mem_percent', 'disk_percent', 'container_down', 'probe_down', 'node_offline')",
            name="ck_alert_rules_metric_type",
        ),
        sa.CheckConstraint("severity IN ('info', 'warning', 'critical')", name="ck_alert_rules_severity"),
    )

    op.create_table(
        "alert_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "rule_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("alert_rules.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("node_id", sa.String(length=80), nullable=False, server_default="system"),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="firing"),
        sa.Column("severity", sa.String(length=20), nullable=False, server_default="warning"),
        sa.Column("metric_value", sa.Float(), nullable=False, server_default="0"),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("notified_channels", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("triggered_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("NOW()")),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("status IN ('firing', 'resolved')", name="ck_alert_events_status"),
    )
    op.create_index("idx_alert_events_rule_status", "alert_events", ["rule_id", "status"])
    op.create_index("idx_alert_events_triggered", "alert_events", [sa.text("triggered_at DESC")])


def downgrade() -> None:
    op.drop_table("alert_events")
    op.drop_table("alert_rules")
    op.drop_table("probe_results")
    op.drop_table("probe_targets")
    op.drop_table("container_snapshots")
    op.drop_table("host_metrics")
    op.drop_table("nodes")
