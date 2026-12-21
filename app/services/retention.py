import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import settings
from app.database import engine

logger = logging.getLogger("vps_pulse.retention")

TIME_SERIES_TABLES = ("host_metrics", "container_snapshots", "probe_results")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def get_postgres_storage_stats(db: Session) -> list[dict[str, Any]]:
    """Query pg_stat_user_tables & relation sizes to observe MVCC dead tuples and index overhead."""
    sql = text(
        """
        SELECT
            s.relname AS table_name,
            s.n_live_tup AS live_tuples,
            s.n_dead_tup AS dead_tuples,
            s.last_vacuum,
            s.last_autovacuum,
            s.last_analyze,
            pg_total_relation_size(s.relid) AS total_bytes,
            pg_table_size(s.relid) AS table_bytes,
            pg_indexes_size(s.relid) AS index_bytes
        FROM pg_stat_user_tables s
        WHERE s.relname IN ('host_metrics', 'container_snapshots', 'probe_results', 'alert_events')
        ORDER BY pg_total_relation_size(s.relid) DESC
        """
    )
    rows = db.execute(sql).mappings().all()
    result: list[dict[str, Any]] = []
    for r in rows:
        live = int(r["live_tuples"] or 0)
        dead = int(r["dead_tuples"] or 0)
        dead_ratio = round((dead / (live + dead) * 100.0), 2) if (live + dead) > 0 else 0.0
        result.append(
            {
                "table_name": r["table_name"],
                "live_tuples": live,
                "dead_tuples": dead,
                "dead_ratio_percent": dead_ratio,
                "total_kb": round(int(r["total_bytes"] or 0) / 1024.0, 1),
                "table_kb": round(int(r["table_bytes"] or 0) / 1024.0, 1),
                "index_kb": round(int(r["index_bytes"] or 0) / 1024.0, 1),
                "last_vacuum": r["last_vacuum"].isoformat() if r["last_vacuum"] else None,
                "last_autovacuum": r["last_autovacuum"].isoformat() if r["last_autovacuum"] else None,
                "last_analyze": r["last_analyze"].isoformat() if r["last_analyze"] else None,
            }
        )
    return result


def delete_expired_in_batches(
    db: Session,
    retention_days: int | None = None,
    batch_size: int = 5000,
    cutoff_override: datetime | None = None,
) -> dict[str, int]:
    """Delete expired time-series rows in bounded batches to avoid long locks & WAL spikes."""
    days = settings.retention_days if retention_days is None else retention_days
    cutoff = cutoff_override or (utcnow() - timedelta(days=days))
    deleted_counts: dict[str, int] = {}

    for table in TIME_SERIES_TABLES:
        total_deleted = 0
        while True:
            stmt = text(
                f"""
                WITH doomed AS (
                    SELECT id FROM {table}
                    WHERE recorded_at < :cutoff
                    ORDER BY recorded_at ASC
                    LIMIT :batch_size
                )
                DELETE FROM {table}
                WHERE id IN (SELECT id FROM doomed)
                """
            )
            res = db.execute(stmt, {"cutoff": cutoff, "batch_size": batch_size})
            count = int(res.rowcount or 0)
            db.commit()
            total_deleted += count
            if count < batch_size:
                break
        deleted_counts[table] = total_deleted

    return deleted_counts


def run_vacuum_analyze() -> list[str]:
    """Run VACUUM (ANALYZE) on time-series tables using AUTOCOMMIT connection."""
    executed: list[str] = []
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        for table in TIME_SERIES_TABLES:
            conn.execute(text(f"VACUUM (ANALYZE) {table}"))
            executed.append(table)
    logger.info("Executed VACUUM (ANALYZE) on tables: %s", ", ".join(executed))
    return executed


def run_retention_maintenance(
    db: Session,
    retention_days: int | None = None,
    force_vacuum: bool = False,
    cutoff_override: datetime | None = None,
) -> dict[str, Any]:
    deleted = delete_expired_in_batches(db, retention_days=retention_days, cutoff_override=cutoff_override)
    total_deleted = sum(deleted.values())
    vacuumed: list[str] = []
    if force_vacuum or total_deleted > 0:
        vacuumed = run_vacuum_analyze()
    return {
        "deleted": deleted,
        "total_deleted": total_deleted,
        "vacuumed_tables": vacuumed,
        "stats": get_postgres_storage_stats(db),
    }
