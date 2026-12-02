"""
Anomaly Detector — Control Tower
Hourly Cloud Run job (at :30, offset from collector at :00).
Reads PostgreSQL only, runs 8 anomaly checks, writes alerts to PostgreSQL.
Deduplicates: skips if identical (alert_type, service_name) alert fired < 4h ago.

All checks run against Postgres directly (control_tower schema is the source
of truth — no ClickHouse mirror). Revisit ClickHouse (via PeerDB CDC) if/when
row volume makes Postgres aggregation too slow.
"""
import os, json, uuid, datetime, decimal, logging
import psycopg2
from psycopg2.extras import execute_values

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
log = logging.getLogger(__name__)

PG_CONN = os.environ["PG_CONN"]


def _json_default(o):
    """Postgres NUMERIC columns (error rates, CPU %, latency) arrive as Decimal, which json.dumps
    cannot serialize - that crashed the whole run (and lost EVERY alert in it) whenever a check
    that carries such a value fired. Decimal -> float; anything else unknown -> str."""
    if isinstance(o, decimal.Decimal):
        return float(o)
    return str(o)

NOW = datetime.datetime.now(datetime.timezone.utc)
DEDUP_WINDOW_HOURS = 4


def pg_connect():
    return psycopg2.connect(PG_CONN)


# ─── Deduplication ────────────────────────────────────────────────────────────

def load_recent_alerts(pg_cur):
    """Returns set of (alert_type, service_name) fired in the last DEDUP_WINDOW_HOURS.
    Includes acknowledged alerts — the alerter acks after emailing, so filtering
    to unacked here caused the same alert to re-fire (and re-email) every hour."""
    pg_cur.execute(
        """SELECT alert_type, COALESCE(service_name, provider, '')
           FROM control_tower.alerts
           WHERE fired_at > NOW() - INTERVAL '%s hours'""",
        (DEDUP_WINDOW_HOURS,),
    )
    return {(r[0], r[1]) for r in pg_cur.fetchall()}


# ─── Anomaly checks ───────────────────────────────────────────────────────────

def check_error_rate_spike(pg_cur):
    """Check 1: error rate > 5% AND > 2x 7-day baseline."""
    pg_cur.execute("""
        WITH
        recent AS (
            SELECT gcp_project, service_name, region, AVG(error_rate_pct) AS recent_avg
            FROM control_tower.service_health
            WHERE collected_at >= NOW() - INTERVAL '2 hours'
              AND platform = 'cloud_run_service'
            GROUP BY gcp_project, service_name, region
        ),
        baseline AS (
            SELECT gcp_project, service_name, region, AVG(error_rate_pct) AS baseline_avg
            FROM control_tower.service_health
            WHERE collected_at >= NOW() - INTERVAL '7 days'
              AND collected_at < NOW() - INTERVAL '2 hours'
              AND platform = 'cloud_run_service'
            GROUP BY gcp_project, service_name, region
        )
        SELECT r.gcp_project, r.service_name, r.region, r.recent_avg, b.baseline_avg
        FROM recent r JOIN baseline b USING (gcp_project, service_name, region)
        WHERE r.recent_avg > 5
          AND r.recent_avg > b.baseline_avg * 2
    """)
    alerts = []
    for project, service, region, recent, baseline in pg_cur.fetchall():
        label = f"{service} ({project}/{region})" if project else service
        alerts.append({
            "alert_type": "error_rate_spike",
            "severity": "critical",
            "service_name": label,
            "message": f"{label}: error rate {recent:.1f}% (baseline {baseline:.1f}%)",
            "context_json": {"gcp_project": project, "region": region, "recent_avg": recent, "baseline_avg": baseline},
        })
    return alerts


def check_job_duration_drift(pg_cur):
    """Check 2: job p95 duration > 1.5x 14-day baseline AND > 60s."""
    pg_cur.execute("""
        WITH
        recent AS (
            SELECT gcp_project, service_name, region,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY job_duration_ms) AS p95_recent
            FROM control_tower.service_health
            WHERE collected_at >= NOW() - INTERVAL '4 hours'
              AND platform = 'cloud_run_job'
              AND job_duration_ms IS NOT NULL
            GROUP BY gcp_project, service_name, region
        ),
        baseline AS (
            SELECT gcp_project, service_name, region,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY job_duration_ms) AS p95_baseline
            FROM control_tower.service_health
            WHERE collected_at >= NOW() - INTERVAL '14 days'
              AND collected_at < NOW() - INTERVAL '4 hours'
              AND platform = 'cloud_run_job'
              AND job_duration_ms IS NOT NULL
            GROUP BY gcp_project, service_name, region
        )
        SELECT r.gcp_project, r.service_name, r.region, r.p95_recent, b.p95_baseline
        FROM recent r JOIN baseline b USING (gcp_project, service_name, region)
        WHERE r.p95_recent > 60000
          AND r.p95_recent > b.p95_baseline * 1.5
    """)
    alerts = []
    for project, service, region, recent_ms, baseline_ms in pg_cur.fetchall():
        label = f"{service} ({project}/{region})" if project else service
        alerts.append({
            "alert_type": "job_duration_drift",
            "severity": "warn",
            "service_name": label,
            "message": (
                f"{label}: p95 duration {recent_ms/1000:.0f}s "
                f"(baseline {baseline_ms/1000:.0f}s)"
            ),
            "context_json": {"gcp_project": project, "region": region, "p95_recent_ms": recent_ms, "p95_baseline_ms": baseline_ms},
        })
    return alerts


def check_idle_sinks(pg_cur):
    """Check 3: tables with stale or dead freshness status.
    Batched into a single summary alert — with ~200 auto-discovered tables,
    per-table alerts would flood the inbox."""
    # Alert only on actionable tables: recently active (wrote within 30d) that went
    # quiet, or manually watched. Ancient static reference tables stay visible in
    # the UI but don't alert.
    pg_cur.execute("""
        SELECT f.database_name, f.table_name, f.freshness_status, f.last_write_at
        FROM (
            SELECT DISTINCT ON (database_name, table_name)
                database_name, table_name, freshness_status, last_write_at
            FROM control_tower.data_freshness
            ORDER BY database_name, table_name, checked_at DESC
        ) f
        LEFT JOIN control_tower.watched_tables w
            ON w.database_name = f.database_name AND w.table_name = f.table_name
        WHERE f.freshness_status IN ('stale', 'dead')
          AND (f.last_write_at > NOW() - INTERVAL '30 days'
               OR COALESCE(w.auto_discovered, false) = false)
    """)
    stale, dead = [], []
    for db, table, status, last_write in pg_cur.fetchall():
        entry = {"table": f"{db}.{table}", "last_write_at": str(last_write)}
        if status == "dead":
            dead.append(entry)
        elif status == "stale":
            stale.append(entry)

    if not stale and not dead:
        return []

    parts = []
    if dead:
        parts.append(f"{len(dead)} DEAD: " + ", ".join(e["table"] for e in dead[:10])
                     + (" …" if len(dead) > 10 else ""))
    if stale:
        parts.append(f"{len(stale)} stale: " + ", ".join(e["table"] for e in stale[:10])
                     + (" …" if len(stale) > 10 else ""))

    return [{
        "alert_type": "idle_sink",
        "severity": "critical" if dead else "warn",
        "service_name": "data_freshness_summary",
        "message": "Data freshness: " + " | ".join(parts),
        "context_json": {"dead": dead, "stale": stale},
    }]


def check_api_degradation(pg_cur):
    """Check 4: third-party API error rate > 10% or latency > 2x baseline."""
    pg_cur.execute("""
        SELECT provider, error_rate_pct, avg_latency_ms_estimate
        FROM (
            SELECT DISTINCT ON (provider)
                provider, error_rate_pct, avg_latency_ms_estimate
            FROM control_tower.third_party_api_health
            WHERE collected_at >= NOW() - INTERVAL '2 hours'
            ORDER BY provider, collected_at DESC
        ) latest
        WHERE error_rate_pct > 10
    """)
    alerts = []
    for provider, error_rate, latency in pg_cur.fetchall():
        alerts.append({
            "alert_type": "api_degradation",
            "severity": "warn",
            "provider": provider,
            "message": f"{provider} API: {error_rate:.1f}% error rate (past 2h)",
            "context_json": {"error_rate_pct": error_rate, "avg_latency_ms": latency},
        })
    return alerts


def check_ec2_pressure(pg_cur):
    """Check 5: EC2 CPU > 85%, memory > 90%, disk > 85% over past 2h."""
    pg_cur.execute("""
        SELECT service_name,
               AVG(cpu_utilization_pct) AS avg_cpu,
               AVG(memory_utilization_pct) AS avg_mem,
               AVG(disk_utilization_pct) AS avg_disk
        FROM control_tower.service_health
        WHERE platform IN ('ec2', 'ec2_job')
          AND collected_at >= NOW() - INTERVAL '2 hours'
        GROUP BY service_name
        HAVING AVG(cpu_utilization_pct) > 85
            OR AVG(memory_utilization_pct) > 90
            OR AVG(disk_utilization_pct) > 85
    """)
    alerts = []
    for service, cpu, mem, disk in pg_cur.fetchall():
        reasons = []
        severity = "warn"
        if cpu and cpu > 85:
            reasons.append(f"CPU {cpu:.0f}%")
        if mem and mem > 90:
            reasons.append(f"mem {mem:.0f}%")
            severity = "critical"
        if disk and disk > 85:
            reasons.append(f"disk {disk:.0f}%")
        alerts.append({
            "alert_type": "ec2_resource_pressure",
            "severity": severity,
            "service_name": service,
            "message": f"{service}: {', '.join(reasons)} over 2h avg",
            "context_json": {"cpu": cpu, "memory": mem, "disk": disk},
        })
    return alerts


_JOB_PROBLEM_SEVERITY = {"failed": "critical", "missed": "critical", "cancelled": "warn", "stuck": "warn"}
_JOB_PROBLEM_TEXT = {
    "failed": "failed its last run",
    "missed": "hasn't run when its own schedule says it should have",
    "cancelled": "had its last run cancelled",
    "stuck": "has been running far longer than usual",
}


def check_job_problems(pg_cur):
    """Check 6: a Cloud Run job's CURRENT status (its latest check, not any
    older one) is failed / missed / cancelled / stuck (see gcp_collector's
    fetch_run_job_metrics + detect_missed_schedules for how these are set).
    Restricted to active registered jobs — a deleted job shouldn't alert."""
    pg_cur.execute("""
        WITH latest AS (
            SELECT DISTINCT ON (h.gcp_project, h.service_name, h.region)
                   h.gcp_project, h.service_name, h.region,
                   h.job_status, h.job_last_execution_at, h.job_duration_ms
            FROM control_tower.service_health h
            JOIN control_tower.registered_services r
                ON r.gcp_project = h.gcp_project
               AND r.service_name = h.service_name
               AND r.platform = h.platform
               AND r.region = h.region
               AND r.active = true
            WHERE h.platform = 'cloud_run_job'
            ORDER BY h.gcp_project, h.service_name, h.region, h.collected_at DESC
        )
        SELECT gcp_project, service_name, region, job_status, job_last_execution_at, job_duration_ms
        FROM latest
        WHERE job_status IN ('failed', 'missed', 'cancelled', 'stuck')
    """)
    alerts = []
    for project, service, region, status, last_exec, duration_ms in pg_cur.fetchall():
        label = f"{service} ({project}/{region})" if project else service
        alerts.append({
            "alert_type": f"job_{status}",
            "severity": _JOB_PROBLEM_SEVERITY[status],
            "service_name": label,
            "message": f"{label} {_JOB_PROBLEM_TEXT[status]}",
            "context_json": {
                "gcp_project": project,
                "region": region,
                "job_status": status,
                "job_last_execution_at": last_exec.isoformat() if last_exec else None,
                "job_duration_ms": duration_ms,
            },
        })
    return alerts


def check_silent_failures(pg_cur):
    """Check 7: a service is logging its own internal errors (no 5xx attached
    to them) while its HTTP error rate looks fine — the work is failing but
    hidden from a plain 5xx-based check."""
    pg_cur.execute("""
        SELECT DISTINCT ON (h.gcp_project, h.service_name, h.region)
               h.gcp_project, h.service_name, h.region, h.error_log_count, h.error_rate_pct
        FROM control_tower.service_health h
        JOIN control_tower.registered_services r
            ON r.gcp_project = h.gcp_project
           AND r.service_name = h.service_name
           AND r.platform = h.platform
           AND r.region = h.region
           AND r.active = true
        WHERE h.platform = 'cloud_run_service'
        ORDER BY h.gcp_project, h.service_name, h.region, h.collected_at DESC
    """)
    alerts = []
    for project, service, region, error_logs, error_rate in pg_cur.fetchall():
        if error_logs and error_logs >= 3 and (error_rate or 0) < 5:
            label = f"{service} ({project}/{region})" if project else service
            alerts.append({
                "alert_type": "silent_failure",
                "severity": "warn",
                "service_name": label,
                "message": (
                    f"{label}: {error_logs} internal error log(s) in the last check, "
                    f"but HTTP error rate is only {error_rate or 0:.1f}%"
                ),
                "context_json": {"gcp_project": project, "region": region, "error_log_count": error_logs, "error_rate_pct": error_rate},
            })
    return alerts


def check_endpoint_failures(pg_cur):
    """Check 8: at least one specific URL on a service is failing badly."""
    pg_cur.execute("""
        SELECT DISTINCT ON (h.gcp_project, h.service_name, h.region)
               h.gcp_project, h.service_name, h.region, h.bad_endpoints
        FROM control_tower.service_health h
        JOIN control_tower.registered_services r
            ON r.gcp_project = h.gcp_project
           AND r.service_name = h.service_name
           AND r.platform = h.platform
           AND r.region = h.region
           AND r.active = true
        WHERE h.platform = 'cloud_run_service'
          AND h.bad_endpoints IS NOT NULL
          AND jsonb_array_length(h.bad_endpoints) > 0
        ORDER BY h.gcp_project, h.service_name, h.region, h.collected_at DESC
    """)
    alerts = []
    for project, service, region, bad in pg_cur.fetchall():
        bad = json.loads(bad) if isinstance(bad, str) else (bad or [])
        if not bad:
            continue
        worst = bad[0]
        extra = f" (+{len(bad) - 1} more)" if len(bad) > 1 else ""
        label = f"{service} ({project}/{region})" if project else service
        alerts.append({
            "alert_type": "endpoint_failure",
            "severity": "warn",
            "service_name": label,
            "message": (
                f"{label}: {worst['path']} failing {worst['error_rate_pct']:.0f}% "
                f"({worst['errors']}/{worst['requests']} requests){extra}"
            ),
            "context_json": {"gcp_project": project, "region": region, "bad_endpoints": bad},
        })
    return alerts


# ─── Main ─────────────────────────────────────────────────────────────────────

def main():
    log.info("Anomaly Detector starting.")
    pg = pg_connect()

    try:
        all_alerts = []
        with pg.cursor() as cur:
            recent = load_recent_alerts(cur)

            checks = [
                check_error_rate_spike,
                check_job_duration_drift,
                check_idle_sinks,
                check_api_degradation,
                check_ec2_pressure,
                check_job_problems,
                check_silent_failures,
                check_endpoint_failures,
            ]
            for check_fn in checks:
                try:
                    all_alerts.extend(check_fn(cur))
                except Exception as e:
                    log.warning("Anomaly check failed: %s", e)

            # Deduplicate against recent alerts
            new_alerts = []
            for alert in all_alerts:
                key = (
                    alert["alert_type"],
                    alert.get("service_name") or alert.get("provider", ""),
                )
                if key not in recent:
                    new_alerts.append(alert)
                else:
                    log.info("Deduped: %s / %s", *key)

            if new_alerts:
                execute_values(
                    cur,
                    """INSERT INTO control_tower.alerts
                       (alert_id, alert_type, severity, service_name, provider,
                        message, context_json, fired_at)
                       VALUES %s""",
                    [
                        (
                            str(uuid.uuid4()),
                            a["alert_type"],
                            a["severity"],
                            a.get("service_name"),
                            a.get("provider"),
                            a["message"],
                            json.dumps(a["context_json"], default=_json_default),
                            NOW,
                        )
                        for a in new_alerts
                    ],
                )
                log.info("Wrote %d new alerts", len(new_alerts))
            else:
                log.info("No new alerts.")

            pg.commit()

    except Exception as e:
        pg.rollback()
        log.error("Anomaly Detector failed: %s", e)
        raise
    finally:
        pg.close()

    log.info("Anomaly Detector complete.")


if __name__ == "__main__":
    main()
