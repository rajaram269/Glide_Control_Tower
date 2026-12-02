"""
GCP Collector — Control Tower
Hourly Cloud Run job. Pulls Cloud Monitoring metrics for all active GCP services,
polls third-party status pages, auto-discovers new Cloud Run services/jobs,
runs the data freshness checker, queries Cloud Logging for API health signals,
then pings healthchecks.io.
"""
import os, json, re, time, datetime, logging
from urllib.parse import urlparse
import requests
import psycopg2
from psycopg2.extras import execute_values
from google.cloud import monitoring_v3, logging as gcp_logging, run_v2, scheduler_v1
from google.cloud.monitoring_v3.types import ListTimeSeriesRequest
import clickhouse_connect

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
log = logging.getLogger(__name__)

PROJECT = os.environ.get("GCP_PROJECT", "seoai-479305")
MONITORED_PROJECTS = [
    p.strip()
    for p in os.environ.get("GCP_PROJECTS", "glideproduction,seoai-479305").split(",")
    if p.strip()
]
PG_CONN = os.environ["PG_CONN"]
CH_HOST = os.environ["CH_HOST"]
CH_USER = os.environ["CH_USER"]
CH_PASS = os.environ["CH_PASS"]
HEALTHCHECK_URL = os.environ.get("HEALTHCHECK_URL", "")

COLLECTION_WINDOW_MINUTES = 65
NOW = datetime.datetime.now(datetime.timezone.utc)
WINDOW_START = NOW - datetime.timedelta(minutes=COLLECTION_WINDOW_MINUTES)

# Statuspage.io providers — use /api/v2/status.json format
STATUSPAGE_PROVIDERS = {
    "openai":     "https://status.openai.com/api/v2/status.json",
    "cloudflare": "https://www.cloudflarestatus.com/api/v2/status.json",
    "cohere":     "https://status.cohere.com/api/v2/status.json",
}

# Google-format providers — use /incidents.json (array of incident objects)
GOOGLE_STATUS_PROVIDERS = {
    "gcp":      "https://status.cloud.google.com/incidents.json",
    "firebase": "https://status.firebase.google.com/incidents.json",
}

STATUS_MAP = {
    "none":     "operational",
    "minor":    "degraded",
    "major":    "partial_outage",
    "critical": "major_outage",
}

# Google incidents severity_impact → our status enum
GOOGLE_IMPACT_MAP = {
    "SERVICE_INFORMATION":  "operational",
    "SERVICE_DISRUPTION":   "partial_outage",
    "SERVICE_UNAVAILABLE":  "major_outage",
}

API_LOG_FILTERS = {
    "openai":    'textPayload =~ "openai" AND (textPayload =~ "RateLimitError|APIError|Timeout")',
    "cohere":    'textPayload =~ "cohere" AND (textPayload =~ "429|TooManyRequestsError")',
    "anthropic": 'textPayload =~ "anthropic" AND severity>="ERROR"',
}


# ─── DB helpers ──────────────────────────────────────────────────────────────

def pg_connect():
    return psycopg2.connect(PG_CONN)


def ch_connect():
    return clickhouse_connect.get_client(
        host=CH_HOST, user=CH_USER, password=CH_PASS,
        port=8443, secure=True
    )


# ─── Cloud Monitoring helpers ────────────────────────────────────────────────

def _metric_interval():
    interval = monitoring_v3.TimeInterval()
    interval.start_time = WINDOW_START
    interval.end_time = NOW
    return interval


def _aggregation(aligner, reducer, period_seconds=3600, group_by=None):
    return monitoring_v3.Aggregation(
        alignment_period={"seconds": period_seconds},
        per_series_aligner=aligner,
        cross_series_reducer=reducer,
        group_by_fields=group_by or ["resource.label.service_name"],
    )


def _list_series(client, project_name, filter_str, aggregation):
    """Wrapper that uses ListTimeSeriesRequest — correct for google-cloud-monitoring 2.x."""
    request = ListTimeSeriesRequest(
        name=project_name,
        filter=filter_str,
        interval=_metric_interval(),
        view=ListTimeSeriesRequest.TimeSeriesView.FULL,
        aggregation=aggregation,
    )
    return list(client.list_time_series(request=request))


# A URL path segment that's a dynamic ID (UUID, cuid, plain numeric, etc.) —
# collapsed to "{id}" so e.g. /api/runs/<uuid> aggregates as one endpoint
# instead of exploding into one bucket per distinct ID ever requested.
_ID_SEGMENT = re.compile(
    r'^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|\d+|[0-9a-zA-Z]{20,})$'
)


def _normalize_path(path):
    return '/'.join('{id}' if _ID_SEGMENT.match(seg) else seg for seg in path.split('/'))


# Endpoint counts as "broken" (not just an unlucky one-off request) once it has
# at least this many requests and at least this fraction are erroring.
_BAD_ENDPOINT_MIN_REQUESTS = 3
_BAD_ENDPOINT_ERROR_FRACTION = 0.5


def _service_log_signals(log_client, service_name, region):
    """One Cloud Logging query per service, covering this collection window,
    producing two "deeper than aggregate 5xx rate" signals:
      - error_log_count: app-level ERROR+ log lines with no 5xx attached — the
        service answered 200 but logged an internal error ("silent failure").
      - bad_endpoints: specific URL paths failing badly even while the
        service's overall error rate looks fine (one broken endpoint hiding
        in otherwise-healthy traffic).
    Cloud Run logs every request's URL/status on its own — no app change
    needed for bad_endpoints. error_log_count only ever finds something for a
    service that logs at ERROR severity itself; most don't today, but this
    picks it up automatically the moment any service starts.
    Returns (error_log_count, bad_endpoints) — (None, None) if the query fails.
    """
    since = WINDOW_START.strftime("%Y-%m-%dT%H:%M:%SZ")
    until = NOW.strftime("%Y-%m-%dT%H:%M:%SZ")
    flt = (
        f'resource.type="cloud_run_revision" '
        f'AND resource.labels.service_name="{service_name}" '
        f'AND resource.labels.location="{region}" '
        f'AND (httpRequest.status>0 OR severity>=ERROR) '
        f'AND timestamp>="{since}" AND timestamp<="{until}"'
    )
    error_log_count = 0
    by_path = {}
    try:
        for entry in log_client.list_entries(filter_=flt, max_results=1000, page_size=500):
            req = entry.http_request or {}
            status = req.get("status") or 0
            if status:
                path = _normalize_path(urlparse(req.get("requestUrl") or "").path or "/")
                d = by_path.setdefault(path, {"requests": 0, "errors": 0})
                d["requests"] += 1
                if status >= 500:
                    d["errors"] += 1
            # A log entry that's severity ERROR+ but not itself a 5xx request —
            # covers both request logs with a non-5xx status and, more often,
            # plain app log lines (no httpRequest at all, status stays 0).
            if (entry.severity or "") in ("ERROR", "CRITICAL", "ALERT", "EMERGENCY") and status < 500:
                error_log_count += 1
    except Exception as e:
        log.warning("Log signals query failed for %s: %s", service_name, e)
        return None, None

    bad_endpoints = sorted(
        (
            {"path": p, "requests": d["requests"], "errors": d["errors"],
             "error_rate_pct": round(100 * d["errors"] / d["requests"], 1)}
            for p, d in by_path.items()
            if d["requests"] >= _BAD_ENDPOINT_MIN_REQUESTS
            and d["errors"] / d["requests"] >= _BAD_ENDPOINT_ERROR_FRACTION
        ),
        key=lambda x: -x["errors"],
    )
    return error_log_count, bad_endpoints


def fetch_run_service_metrics(client, project, service_name, region, log_client=None):
    """Returns dict of metrics for a Cloud Run service."""
    project_name = f"projects/{project}"
    rf = (
        f'resource.type="cloud_run_revision" '
        f'AND resource.labels.service_name="{service_name}" '
        f'AND resource.labels.location="{region}"'
    )
    result = {
        "request_count": None, "error_count": None,
        "p50_latency_ms": None, "p95_latency_ms": None, "p99_latency_ms": None,
        "instance_count": None, "error_log_count": None, "bad_endpoints": None,
    }

    # Request count — DELTA metric: use ALIGN_DELTA to get raw integer counts per period
    # Empty series = no traffic in window → 0, not NULL. NULL only on API failure.
    try:
        series = _list_series(
            client, project_name,
            f'{rf} AND metric.type="run.googleapis.com/request_count"',
            _aggregation(
                monitoring_v3.Aggregation.Aligner.ALIGN_DELTA,
                monitoring_v3.Aggregation.Reducer.REDUCE_SUM,
            ),
        )
        result["request_count"] = sum(p.value.int64_value for s in series for p in s.points)

        # 5xx errors — same DELTA approach
        err_series = _list_series(
            client, project_name,
            f'{rf} AND metric.type="run.googleapis.com/request_count" '
            f'AND metric.labels.response_code_class="5xx"',
            _aggregation(
                monitoring_v3.Aggregation.Aligner.ALIGN_DELTA,
                monitoring_v3.Aggregation.Reducer.REDUCE_SUM,
            ),
        )
        result["error_count"] = sum(p.value.int64_value for s in err_series for p in s.points)
    except Exception as e:
        log.warning("request_count fetch failed for %s: %s", service_name, e)

    # Latency percentiles
    PERCENTILE_ALIGNERS = {
        50: monitoring_v3.Aggregation.Aligner.ALIGN_PERCENTILE_50,
        95: monitoring_v3.Aggregation.Aligner.ALIGN_PERCENTILE_95,
        99: monitoring_v3.Aggregation.Aligner.ALIGN_PERCENTILE_99,
    }
    for pct, key in [(50, "p50_latency_ms"), (95, "p95_latency_ms"), (99, "p99_latency_ms")]:
        try:
            lat_series = _list_series(
                client, project_name,
                f'{rf} AND metric.type="run.googleapis.com/request_latencies"',
                monitoring_v3.Aggregation(
                    alignment_period={"seconds": 3600},
                    per_series_aligner=PERCENTILE_ALIGNERS[pct],
                    cross_series_reducer=monitoring_v3.Aggregation.Reducer.REDUCE_MEAN,
                ),
            )
            if lat_series and lat_series[0].points:
                result[key] = round(lat_series[0].points[0].value.double_value, 2)
        except Exception as e:
            log.warning("latency p%d fetch failed for %s: %s", pct, service_name, e)

    # Instance count
    try:
        inst_series = _list_series(
            client, project_name,
            f'{rf} AND metric.type="run.googleapis.com/container/instance_count"',
            _aggregation(
                monitoring_v3.Aggregation.Aligner.ALIGN_MEAN,
                monitoring_v3.Aggregation.Reducer.REDUCE_SUM,
            ),
        )
        if inst_series and inst_series[0].points:
            # ALIGN_MEAN converts int64 gauge to double
            v = inst_series[0].points[0].value
            result["instance_count"] = int(v.double_value or v.int64_value)
        else:
            result["instance_count"] = 0  # no series = scaled to zero
    except Exception as e:
        log.warning("instance_count fetch failed for %s: %s", service_name, e)

    if result["request_count"] is not None:
        rc = result["request_count"]
        ec = result["error_count"] or 0
        result["error_rate_pct"] = round(ec / rc * 100, 3) if rc > 0 else 0.0

    if log_client is not None:
        result["error_log_count"], result["bad_endpoints"] = _service_log_signals(
            log_client, service_name, region)

    return result


def fetch_run_job_metrics(executions_client, project, job_name, region, duration_baseline_ms=None):
    """Returns dict of metrics for a Cloud Run job — its most recent execution via
    the Cloud Run Admin API. Deterministic regardless of when the job last ran
    (the old Cloud Monitoring window approach returned NULLs for any job that
    didn't complete within the past hour).

    job_status is one of: succeeded, failed, cancelled, running, stuck.
    A still-running execution used to be skipped here entirely, silently falling
    back to whatever the PREVIOUS execution reported — so a job stuck running for
    hours looked identical to "ran fine a while ago" on the dashboard. Now it's
    classified as "running" normally, or "stuck" if it's gone well past how long
    this job normally takes (duration_baseline_ms — its own 14-day p95, so the
    threshold is specific to each job rather than one guessed global cutoff)."""
    result = {
        "job_exit_code": None, "job_duration_ms": None, "job_status": None,
        "job_last_execution_at": None,
    }

    try:
        parent = f"projects/{project}/locations/{region}/jobs/{job_name}"
        # API returns executions newest-first; only need the most recent one.
        # Empty result (0 executions) here usually means job_name/region is wrong —
        # log so mis-registered jobs (see registered_services) surface instead of
        # silently staying blank forever.
        found_any = False
        executions_iter = iter(executions_client.list_executions(parent=parent))
        execution = next(executions_iter, None)
        if execution is not None:
            found_any = True
            start = execution.start_time or execution.create_time
            if execution.completion_time:
                if execution.cancelled_count:
                    result["job_status"] = "cancelled"
                elif execution.failed_count:
                    result["job_status"] = "failed"
                else:
                    result["job_status"] = "succeeded"
                result["job_exit_code"] = 0 if result["job_status"] == "succeeded" else 1
                result["job_last_execution_at"] = execution.completion_time
                if start:
                    result["job_duration_ms"] = int(
                        (execution.completion_time - start).total_seconds() * 1000)
            else:
                # Still running (or queued to start). If DB has no 14d baseline yet
                # (e.g. brand-new project/job), derive a baseline from up to 5 recent
                # completed executions already in this list_executions response so
                # long-running jobs (2-4h) are never falsely flagged as "stuck".
                baseline_ms = duration_baseline_ms
                if not baseline_ms:
                    prev_durations = []
                    for prev in executions_iter:
                        p_start = prev.start_time or prev.create_time
                        if prev.completion_time and p_start:
                            prev_durations.append(
                                int((prev.completion_time - p_start).total_seconds() * 1000)
                            )
                            if len(prev_durations) >= 5:
                                break
                    if prev_durations:
                        baseline_ms = max(prev_durations)
                elapsed_ms = max(0, int((NOW - start).total_seconds() * 1000)) if start else None
                if baseline_ms and elapsed_ms is not None:
                    stuck_threshold_ms = max(900_000, baseline_ms * 3)
                    result["job_status"] = "stuck" if elapsed_ms > stuck_threshold_ms else "running"
                else:
                    result["job_status"] = "running"
                result["job_duration_ms"] = elapsed_ms       # how long it's been running so far
                result["job_last_execution_at"] = start      # when this (unfinished) run started
        if not found_any:
            log.warning(
                "No executions found for job %s in %s — check registered_services.region "
                "matches where the job is actually deployed.", job_name, region,
            )
    except Exception as e:
        log.warning("job metrics fetch failed for %s: %s", job_name, e)

    return result


# ─── Status page polling ─────────────────────────────────────────────────────

def _poll_statuspage_io(provider, url):
    """Poll a statuspage.io /api/v2/status.json endpoint."""
    r = requests.get(url, timeout=10)
    r.raise_for_status()
    data = r.json()
    indicator = data.get("status", {}).get("indicator", "unknown")
    overall = STATUS_MAP.get(indicator, "unknown")
    components = []
    if overall != "operational":
        try:
            comp_url = url.replace("/status.json", "/components.json")
            cr = requests.get(comp_url, timeout=10)
            cr.raise_for_status()
            comps = cr.json().get("components", [])
            components = [c["name"] for c in comps if c.get("status") != "operational"]
        except Exception:
            pass
    return overall, components


def _poll_google_incidents(provider, url):
    """Poll a Google-format /incidents.json endpoint."""
    r = requests.get(url, timeout=10)
    r.raise_for_status()
    incidents = r.json()
    # Active incidents have end=None
    active = [i for i in incidents if i.get("end") is None]
    if not active:
        return "operational", []
    # Worst impact wins
    impacts = [i.get("most_recent_update", {}).get("status", "SERVICE_DISRUPTION") for i in active]
    worst = "SERVICE_UNAVAILABLE" if "SERVICE_UNAVAILABLE" in impacts else "SERVICE_DISRUPTION"
    overall = GOOGLE_IMPACT_MAP.get(worst, "partial_outage")
    affected = list({
        p["title"]
        for i in active
        for p in i.get("affected_products", [])
    })
    return overall, affected


def poll_status_pages(pg_cur):
    log.info("Polling status pages...")
    rows = []

    all_providers = list(STATUSPAGE_PROVIDERS.items()) + list(GOOGLE_STATUS_PROVIDERS.items())
    for provider, url in all_providers:
        try:
            if provider in GOOGLE_STATUS_PROVIDERS:
                overall, components = _poll_google_incidents(provider, url)
            else:
                overall, components = _poll_statuspage_io(provider, url)

            rows.append((provider, url, overall, json.dumps(components), NOW))
            log.info("Status %s: %s", provider, overall)
        except Exception as e:
            log.warning("Status page poll failed for %s: %s", provider, e)
            rows.append((provider, url, "unknown", json.dumps([]), NOW))

    if rows:
        execute_values(
            pg_cur,
            """INSERT INTO control_tower.provider_status
               (provider, status_page_url, overall_status, affected_components, polled_at)
               VALUES %s""",
            rows,
        )
        log.info("Wrote %d provider_status rows", len(rows))


# ─── BrightData account health ────────────────────────────────────────────────
#
# BrightData has no public status page like the STATUSPAGE_PROVIDERS above, so
# this checks our own account directly instead: confirms the API key still
# works and lists active zones (proxy/SERP/unlocker products on the account).
# NOT balance/quota — the account's API token doesn't have that permission
# (BrightData returns "API key lacks the required permissions" on the balance
# endpoint). Shown as unmonitored on the dashboard rather than guessed at.
_BRIGHTDATA_BALANCE_URL = "https://api.brightdata.com/customer/balance"


def check_brightdata(pg_cur):
    api_key = os.environ.get("BRIGHTDATA_API_KEY", "").strip()
    if not api_key:
        return  # not configured — leave BrightData showing as unmonitored
    try:
        r = requests.get(_BRIGHTDATA_BALANCE_URL,
                          headers={"Authorization": f"Bearer {api_key}"}, timeout=15)
        r.raise_for_status()
        data = r.json()
        balance = data.get("balance")
        # major_outage covers both "can't reach/auth to the API" and "account is
        # out of money" — both mean BrightData calls will start failing.
        status = "major_outage" if balance is not None and balance <= 0 else "operational"
        components = [f"Balance: ${balance:,.2f}" if balance is not None else "Balance: unknown"]
        log.info("BrightData: balance=%s", balance)
    except Exception as e:
        status, components = "major_outage", [f"Check failed: {e}"[:200]]
        log.warning("BrightData health check failed: %s", e)

    pg_cur.execute(
        """INSERT INTO control_tower.provider_status
           (provider, status_page_url, overall_status, affected_components, polled_at)
           VALUES (%s, %s, %s, %s, %s)""",
        ("brightdata", _BRIGHTDATA_BALANCE_URL, status, json.dumps(components), NOW),
    )


_CAPSOLVER_BALANCE_URL = "https://api.capsolver.com/getBalance"


def check_capsolver(pg_cur):
    api_key = os.environ.get("CAPSOLVER_API_KEY", "").strip()
    if not api_key:
        return  # not configured — leave Capsolver showing as unmonitored
    try:
        r = requests.post(_CAPSOLVER_BALANCE_URL, json={"clientKey": api_key}, timeout=15)
        r.raise_for_status()
        data = r.json()
        error_id = data.get("errorId", 0)
        balance = data.get("balance")
        if error_id != 0 or balance is None:
            err_msg = data.get("errorDescription") or data.get("errorCode") or f"errorId {error_id}"
            status, components = "major_outage", [f"Capsolver API error: {err_msg}"]
        elif balance <= 0:
            status, components = "major_outage", ["Balance: $0.00 (Exhausted)"]
        else:
            status = "operational"
            components = [f"Balance: ${balance:,.2f}"]
        log.info("Capsolver: balance=%s status=%s", balance, status)
    except requests.exceptions.HTTPError as e:
        status_code = e.response.status_code if e.response is not None else "Unknown"
        status, components = "major_outage", [f"API check failed (HTTP {status_code})"]
        log.warning("Capsolver health check failed: %s", e)
    except Exception as e:
        status, components = "major_outage", ["API connection failed"]
        log.warning("Capsolver health check failed: %s", e)

    pg_cur.execute(
        """INSERT INTO control_tower.provider_status
           (provider, status_page_url, overall_status, affected_components, polled_at)
           VALUES (%s, %s, %s, %s, %s)""",
        ("capsolver", _CAPSOLVER_BALANCE_URL, status, json.dumps(components), NOW),
    )


# ─── HikerAPI account health ──────────────────────────────────────────────────
_HIKER_BALANCE_URL = "https://api.hikerapi.com/sys/balance"


def check_hiker(pg_cur):
    api_key = os.environ.get("HIKER_API_KEY", "").strip()
    if not api_key:
        return  # not configured
    try:
        r = requests.get(
            _HIKER_BALANCE_URL,
            headers={"x-access-key": api_key, "User-Agent": "GlideControlTower/1.0"},
            timeout=15,
        )
        r.raise_for_status()
        data = r.json()
        amount = data.get("amount")
        currency = data.get("currency", "USD")
        requests_count = data.get("requests")
        if amount is not None and amount <= 0:
            status = "major_outage"
            components = [f"Balance: {amount} {currency} (Exhausted)"]
        else:
            status = "operational"
            components = [
                f"Balance: ${amount:,.2f}" if currency == "USD" and amount is not None else f"Balance: {amount} {currency}"
            ]
        log.info("Hiker: balance=%s %s status=%s", amount, currency, status)
    except requests.exceptions.HTTPError as e:
        status_code = e.response.status_code if e.response is not None else "Unknown"
        status, components = "major_outage", [f"API check failed (HTTP {status_code})"]
        log.warning("Hiker health check failed: %s", e)
    except Exception as e:
        status, components = "major_outage", [f"Check failed: {e}"[:200]]
        log.warning("Hiker health check failed: %s", e)

    pg_cur.execute(
        """INSERT INTO control_tower.provider_status
           (provider, status_page_url, overall_status, affected_components, polled_at)
           VALUES (%s, %s, %s, %s, %s)""",
        ("hiker", "https://hikerapi.com/", status, json.dumps(components), NOW),
    )


# ─── Gemini API health ────────────────────────────────────────────────────────
_GEMINI_MODELS_URL = "https://generativelanguage.googleapis.com/v1beta/models"


def check_gemini(pg_cur):
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return  # not configured
    try:
        r = requests.get(
            f"{_GEMINI_MODELS_URL}?key={api_key}",
            headers={"User-Agent": "GlideControlTower/1.0"},
            timeout=15,
        )
        r.raise_for_status()
        data = r.json()
        models = [m.get("name", "") for m in data.get("models", []) if "gemini" in m.get("name", "")]
        status = "operational"
        components = []
        log.info("Gemini: %d models accessible status=%s", len(models), status)
    except requests.exceptions.HTTPError as e:
        status_code = e.response.status_code if e.response is not None else "Unknown"
        status, components = "major_outage", [f"API check failed (HTTP {status_code})"]
        log.warning("Gemini health check failed: %s", e)
    except Exception as e:
        status, components = "major_outage", [f"Check failed: {e}"[:200]]
        log.warning("Gemini health check failed: %s", e)

    pg_cur.execute(
        """INSERT INTO control_tower.provider_status
           (provider, status_page_url, overall_status, affected_components, polled_at)
           VALUES (%s, %s, %s, %s, %s)""",
        ("gemini", "https://ai.google.dev/", status, json.dumps(components), NOW),
    )


# ─── Anthropic account health ─────────────────────────────────────────────────
#
# Used to just poll status.anthropic.com — that only answers "is Anthropic's
# service itself down", not "does OUR key still work". An expired key showed
# green/operational for weeks because of this (Anthropic was never down, only
# our key was). This instead calls the API directly with our own key — the
# cheapest possible real call (lists models, no tokens spent) — so a dead key
# shows red immediately, labeled clearly rather than a generic outage.
_ANTHROPIC_MODELS_URL = "https://api.anthropic.com/v1/models"


def check_anthropic(pg_cur):
    api_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not api_key:
        return  # not configured
    try:
        r = requests.get(
            _ANTHROPIC_MODELS_URL,
            headers={"x-api-key": api_key, "anthropic-version": "2023-06-01",
                     "User-Agent": "GlideControlTower/1.0"},
            timeout=15,
        )
        if r.status_code == 401:
            status, components = "major_outage", ["Key expired or invalid"]
        elif r.status_code == 400 and "workspace" in r.text.lower():
            status, components = "major_outage", ["Key needs a workspace ID (wrong key type)"]
        else:
            r.raise_for_status()
            status, components = "operational", []
        log.info("Anthropic: status=%s", status)
    except requests.exceptions.HTTPError as e:
        status_code = e.response.status_code if e.response is not None else "Unknown"
        status, components = "major_outage", [f"API check failed (HTTP {status_code})"]
        log.warning("Anthropic health check failed: %s", e)
    except Exception as e:
        status, components = "major_outage", [f"Check failed: {e}"[:200]]
        log.warning("Anthropic health check failed: %s", e)

    pg_cur.execute(
        """INSERT INTO control_tower.provider_status
           (provider, status_page_url, overall_status, affected_components, polled_at)
           VALUES (%s, %s, %s, %s, %s)""",
        ("anthropic", _ANTHROPIC_MODELS_URL, status, json.dumps(components), NOW),
    )


# ─── OpenAI key health ─────────────────────────────────────────────────────
#
# Same problem as Anthropic above: polling status.openai.com only answers "is
# OpenAI itself down", not "does OUR key work". Confirmed in prod: Sentinel's own
# key (ct-sentinel-openai-key) sat dead with a 401 for an extended stretch while
# this would have shown green the whole time, since nothing ever tested OUR
# credential. There are two separate OpenAI keys in this project and one dying
# doesn't mean the other did — checked and shown separately, by name, so it's
# clear which credential actually broke.
_OPENAI_MODELS_URL = "https://api.openai.com/v1/models"


def _check_openai_key(pg_cur, provider_name, api_key):
    if not api_key:
        return  # not configured
    try:
        r = requests.get(
            _OPENAI_MODELS_URL,
            headers={"Authorization": f"Bearer {api_key}", "User-Agent": "GlideControlTower/1.0"},
            timeout=15,
        )
        if r.status_code == 401:
            status, components = "major_outage", ["Key expired or invalid"]
        else:
            r.raise_for_status()
            status, components = "operational", []
        log.info("%s: status=%s", provider_name, status)
    except requests.exceptions.HTTPError as e:
        status_code = e.response.status_code if e.response is not None else "Unknown"
        status, components = "major_outage", [f"API check failed (HTTP {status_code})"]
        log.warning("%s health check failed: %s", provider_name, e)
    except Exception as e:
        status, components = "major_outage", [f"Check failed: {e}"[:200]]
        log.warning("%s health check failed: %s", provider_name, e)

    pg_cur.execute(
        """INSERT INTO control_tower.provider_status
           (provider, status_page_url, overall_status, affected_components, polled_at)
           VALUES (%s, %s, %s, %s, %s)""",
        (provider_name, _OPENAI_MODELS_URL, status, json.dumps(components), NOW),
    )


def check_openai_keys(pg_cur):
    _check_openai_key(pg_cur, "openai_key", os.environ.get("OPENAI_API_KEY", "").strip())
    _check_openai_key(pg_cur, "openai_sentinel_key",
                       os.environ.get("SENTINEL_OPENAI_API_KEY", "").strip())


# ─── Auto-discovery ──────────────────────────────────────────────────────────

# Historical default kept only as a last-resort fallback (see below) — discovery
# itself no longer limits to these regions.
MONITORED_REGIONS = ["asia-south1", "us-central1", "us-west1"]

# Every region Cloud Run Jobs is available in (per Google's published region
# list). The Jobs API has no "list all regions" or wildcard-location method
# (unlike Services — see below), so this is checked in full every run instead
# of a short hand-picked list. Missing a region here would silently make
# Control Tower blind to any job deployed there, the exact problem this list
# replaces. A new Google Cloud region is a rare, deliberate rollout, so a
# static list is low-maintenance; staleness only means a brand-new region takes
# a code update to pick up — it can never cause a *real* job to look deleted.
ALL_RUN_REGIONS = [
    "asia-east1", "asia-east2", "asia-northeast1", "asia-northeast2", "asia-northeast3",
    "asia-south1", "asia-south2", "asia-southeast1", "asia-southeast2",
    "australia-southeast1", "australia-southeast2",
    "europe-central2", "europe-north1", "europe-southwest1",
    "europe-west1", "europe-west2", "europe-west3", "europe-west4",
    "europe-west6", "europe-west8", "europe-west9", "europe-west12",
    "me-central1", "me-central2", "me-west1",
    "northamerica-northeast1", "northamerica-northeast2",
    "southamerica-east1", "southamerica-west1",
    "us-central1", "us-east1", "us-east4", "us-east5", "us-south1",
    "us-west1", "us-west2", "us-west3", "us-west4",
]


def auto_discover(pg_cur):
    log.info("Auto-discovering Cloud Run services and jobs across %s (all regions)...", MONITORED_PROJECTS)
    run_client = run_v2.ServicesClient()
    jobs_client = run_v2.JobsClient()

    for project in MONITORED_PROJECTS:
        seen_rows = {}          # (project, name, platform, region) -> tuple
        listing_complete = True # false if any listing call failed for this project

        # Services — locations/- is a documented wildcard: one call lists every region at once.
        try:
            for svc in run_client.list_services(parent=f"projects/{project}/locations/-"):
                name = svc.name.split("/")[-1]
                region = svc.name.split("/")[-3]
                if name.startswith("ct-"):
                    continue
                key = (project, name, "cloud_run_service", region)
                seen_rows[key] = (project, name, "cloud_run_service", region, "gcp", True)
        except Exception as e:
            listing_complete = False
            log.warning("[%s] Service discovery failed: %s", project, e)

        # Jobs — no wildcard support on this API, so every real Cloud Run region is checked.
        for region in ALL_RUN_REGIONS:
            try:
                for job in jobs_client.list_jobs(parent=f"projects/{project}/locations/{region}"):
                    name = job.name.split("/")[-1]
                    if name.startswith("ct-"):
                        continue
                    key = (project, name, "cloud_run_job", region)
                    seen_rows[key] = (project, name, "cloud_run_job", region, "gcp", True)
            except Exception as e:
                if getattr(e, "reason", None) == "LOCATION_POLICY_VIOLATED":
                    log.info("[%s] Region %s unavailable (org location policy) — skipping", project, region)
                else:
                    listing_complete = False
                    log.warning("[%s] Job discovery failed for %s: %s", project, region, e)

        # Upsert every live (project, name, platform, region) — new ones are added and
        # previously retired ones that were recreated in the same region are reactivated.
        if seen_rows:
            execute_values(
                pg_cur,
                """INSERT INTO control_tower.registered_services
                   (gcp_project, service_name, platform, region, cloud, active)
                   VALUES %s
                   ON CONFLICT (gcp_project, service_name, platform, region)
                   DO UPDATE SET active = true""",
                list(seen_rows.values()),
            )
            log.info("[%s] Synced %d live Cloud Run services/jobs", project, len(seen_rows))

        # Retire services/jobs deleted from this project/region so moving a job from
        # us-central1 -> asia-south1 immediately retires us-central1 and keeps asia-south1.
        if listing_complete:
            pg_cur.execute(
                """SELECT id, service_name, platform, region
                   FROM control_tower.registered_services
                   WHERE active = true AND cloud = 'gcp' AND gcp_project = %s
                     AND platform IN ('cloud_run_service', 'cloud_run_job')""",
                (project,),
            )
            stale_ids = [
                row_id for row_id, name, platform, region in pg_cur.fetchall()
                if (project, name, platform, region) not in seen_rows
            ]
            if stale_ids:
                pg_cur.execute(
                    "UPDATE control_tower.registered_services SET active = false WHERE id = ANY(%s)",
                    (stale_ids,),
                )
                log.info("[%s] Marked %d deleted services/jobs inactive", project, pg_cur.rowcount)
        else:
            log.warning("[%s] Skipping deleted-service/job cleanup this run — listing was incomplete", project)


# ─── Cloud Scheduler jobs (all targets, all regions) ──────────────────────────
#
# Every Cloud Scheduler job in the project, auto-discovered each run — new
# schedulers appear on their own, deleted ones are marked inactive. Regions are
# listed from the API (not MONITORED_REGIONS) so a scheduler created in any
# region is picked up. target_type/target_name record what each one triggers:
# a Cloud Run Job (:run endpoint), a plain HTTP endpoint (cron logic inside a
# service, e.g. agenteye's /api/cron/* routes), Pub/Sub, or App Engine.

_RUN_JOB_TARGET = re.compile(r"run\.googleapis\.com.*?/jobs/([^/:]+):run$")


def _scheduler_target(job):
    if job.http_target and job.http_target.uri:
        uri = job.http_target.uri
        m = _RUN_JOB_TARGET.search(uri)
        return ("cloud_run_job", m.group(1), uri) if m else ("http", None, uri)
    if job.pubsub_target and job.pubsub_target.topic_name:
        topic = job.pubsub_target.topic_name
        return "pubsub", topic.split("/")[-1], topic
    if job.app_engine_http_target and job.app_engine_http_target.relative_uri:
        return "app_engine", None, job.app_engine_http_target.relative_uri
    return None, None, None


def collect_scheduler_status(pg_cur):
    log.info("Checking Cloud Scheduler jobs across %s (all targets, all regions)...", MONITORED_PROJECTS)
    client = scheduler_v1.CloudSchedulerClient()

    for project in MONITORED_PROJECTS:
        rows = []
        seen_keys = set()
        listing_complete = True

        try:
            regions = [loc.location_id for loc in
                       client.list_locations({"name": f"projects/{project}"}).locations]
        except Exception as e:
            log.warning("[%s] Scheduler location listing failed, falling back to monitored regions: %s", project, e)
            regions, listing_complete = MONITORED_REGIONS, False

        for region in regions:
            parent = f"projects/{project}/locations/{region}"
            try:
                for job in client.list_jobs(parent=parent):
                    target_type, target_name, uri = _scheduler_target(job)
                    name = job.name.split("/")[-1]
                    last_attempt = job.last_attempt_time if job.last_attempt_time else None
                    if last_attempt is None:
                        status = "never run"
                    elif job.status.code == 0:
                        status = "ok"
                    else:
                        status = f"error (code {job.status.code})"
                    seen_keys.add((name, region))
                    rows.append((project, name, job.schedule, uri, region, True, last_attempt, status, NOW,
                                 target_type, target_name, job.state.name, job.time_zone or None))
            except Exception as e:
                listing_complete = False
                log.warning("[%s] Scheduler job listing failed for %s: %s", project, region, e)

        if rows:
            execute_values(
                pg_cur,
                """INSERT INTO control_tower.scheduler_jobs
                   (gcp_project, scheduler_name, schedule, target_uri, region, active,
                    last_attempt_at, last_attempt_status, checked_at,
                    target_type, target_name, state, time_zone)
                   VALUES %s
                   ON CONFLICT (gcp_project, scheduler_name, region) DO UPDATE SET
                       schedule = EXCLUDED.schedule,
                       target_uri = EXCLUDED.target_uri,
                       active = true,
                       last_attempt_at = EXCLUDED.last_attempt_at,
                       last_attempt_status = EXCLUDED.last_attempt_status,
                       checked_at = EXCLUDED.checked_at,
                       target_type = EXCLUDED.target_type,
                       target_name = EXCLUDED.target_name,
                       state = EXCLUDED.state,
                       time_zone = EXCLUDED.time_zone""",
                rows,
            )
            log.info("[%s] Upserted %d scheduler jobs across %d regions", project, len(rows), len(regions))

        if listing_complete:
            pg_cur.execute(
                """SELECT id, scheduler_name, region
                   FROM control_tower.scheduler_jobs
                   WHERE active = true AND gcp_project = %s""",
                (project,),
            )
            stale_ids = [
                row_id for row_id, name, region in pg_cur.fetchall()
                if (name, region) not in seen_keys
            ]
            if stale_ids:
                pg_cur.execute(
                    "UPDATE control_tower.scheduler_jobs SET active = false WHERE id = ANY(%s)",
                    (stale_ids,),
                )
                log.info("[%s] Marked %d deleted scheduler jobs inactive", project, pg_cur.rowcount)


# ─── Missed-schedule detection ────────────────────────────────────────────────
#
# A Cloud Run job whose triggering schedule silently stopped firing (deleted
# trigger, wrong IAM role, quota, etc.) otherwise looks identical on the
# dashboard to a job that simply "hasn't run yet" — nothing distinguishes
# "not due" from "should have fired and didn't". This compares each job's own
# cron schedule to when it actually last ran and flags the gap.
#
# Grace period is one full collector cycle (this job runs hourly) so ordinary
# scheduling jitter or a slightly-late collector run never gets misread as a
# broken schedule.
CRON_GRACE_MINUTES = 60


def detect_missed_schedules(pg_cur):
    from croniter import croniter
    from zoneinfo import ZoneInfo

    pg_cur.execute("""
        SELECT h.gcp_project, h.service_name, h.region, s.schedule, s.time_zone, h.job_last_execution_at
        FROM control_tower.scheduler_jobs s
        JOIN control_tower.service_health h
            ON h.gcp_project = s.gcp_project
           AND h.service_name = s.target_name
           AND h.platform = 'cloud_run_job'
           AND h.collected_at = %s
           AND (
               s.target_uri LIKE '%%/locations/' || h.region || '/%%'
               OR s.target_uri LIKE 'https://' || h.region || '-run.googleapis.com/%%'
               OR h.region = s.region
           )
        WHERE s.active AND s.target_type = 'cloud_run_job' AND s.schedule IS NOT NULL
          AND (s.state IS NULL OR s.state = 'ENABLED')
          AND h.job_status NOT IN ('running', 'stuck')
    """, (NOW,))

    missed = []
    for project, job_name, region, cron_expr, tz_name, last_exec in pg_cur.fetchall():
        if not last_exec:
            continue  # never having run at all is already flagged separately
        try:
            tz = ZoneInfo(tz_name) if tz_name else datetime.timezone.utc
            expected_next = croniter(cron_expr, last_exec.astimezone(tz)).get_next(datetime.datetime)
        except Exception as e:
            log.warning("Cron parse failed for %s/%s (%r, tz=%r): %s", project, job_name, cron_expr, tz_name, e)
            continue
        overdue_by = NOW - expected_next.astimezone(datetime.timezone.utc)
        if overdue_by > datetime.timedelta(minutes=CRON_GRACE_MINUTES):
            missed.append((project, job_name, region))

    if missed:
        for project, job_name, region in set(missed):
            pg_cur.execute(
                """UPDATE control_tower.service_health SET job_status = 'missed'
                   WHERE gcp_project = %s AND service_name = %s AND region = %s
                     AND platform = 'cloud_run_job' AND collected_at = %s""",
                (project, job_name, region, NOW),
            )
        log.info("Flagged %d job(s) as missed (schedule overdue): %s", len(set(missed)), sorted(set(missed)))


# ─── Data freshness checker ──────────────────────────────────────────────────

def auto_discover_watched_tables(pg_cur, ch_client):
    """Register every PeerDB-mirrored ClickHouse table (has _peerdb_synced_at)
    for freshness monitoring. Skips raw-mirror staging tables, backups, and
    empty tables. Existing rows keep their cadence (ON CONFLICT DO NOTHING),
    so manually tuned tables are never overwritten."""
    log.info("Auto-discovering ClickHouse tables for freshness monitoring...")
    try:
        result = ch_client.query("""
            SELECT c.database, c.table
            FROM system.columns c
            INNER JOIN system.tables t ON t.database = c.database AND t.name = c.table
            WHERE c.name = '_peerdb_synced_at'
              AND c.table NOT LIKE '\\_peerdb\\_raw\\_mirror%'
              AND c.table NOT LIKE '%\\_backup\\_2%'
              AND t.total_rows > 0
            ORDER BY c.database, c.table
        """)
    except Exception as e:
        log.warning("ClickHouse auto-discovery query failed: %s", e)
        return

    # 26h default cadence: most PeerDB syncs are daily; stale kicks in at 3x (78h).
    rows = [(db, table, "_peerdb_synced_at", 1560, True, True)
            for db, table in result.result_rows]
    if not rows:
        log.info("No PeerDB-mirrored tables found.")
        return

    execute_values(
        pg_cur,
        """INSERT INTO control_tower.watched_tables
           (database_name, table_name, freshness_column, expected_cadence_minutes,
            active, auto_discovered)
           VALUES %s
           ON CONFLICT (database_name, table_name) DO NOTHING""",
        rows,
    )
    log.info("Auto-discovery: %d PeerDB-mirrored tables registered/confirmed.", len(rows))


FRESHNESS_BATCH_SIZE = 40  # tables per UNION ALL query — 328 watched tables in ~9 queries


def _freshness_status(last_write, cadence):
    if last_write is None or last_write.year <= 1970:  # CH max() on empty set = epoch
        return "dead", None
    last_write = last_write.replace(tzinfo=datetime.timezone.utc)
    age_minutes = (NOW - last_write).total_seconds() / 60
    if age_minutes <= cadence:
        return "fresh", last_write
    elif age_minutes <= cadence * 3:
        return "stale", last_write
    return "dead", last_write


def _effective_cadence(configured, active_days_21d, auto_discovered):
    """Adaptive cadence for auto-discovered tables: weekly syncs (hector, shopflo,
    nykaa run Mondays) must not be flagged dead on a 26h default. Manually
    configured tables always keep their cadence."""
    if not auto_discovered:
        return configured
    if active_days_21d >= 10:          # syncs ~daily
        return configured
    if active_days_21d >= 2:           # periodic (weekly-ish)
        return max(configured, 10080)  # 7 days → stale after 21d
    return configured                  # inactive — dead is dead


def check_data_freshness(pg_cur, ch_client):
    log.info("Checking data freshness...")
    pg_cur.execute(
        "SELECT database_name, table_name, freshness_column, expected_cadence_minutes, "
        "       auto_discovered "
        "FROM control_tower.watched_tables WHERE active = true"
    )
    tables = pg_cur.fetchall()
    if not tables:
        log.info("No watched tables configured yet.")
        return

    rows = []
    for i in range(0, len(tables), FRESHNESS_BATCH_SIZE):
        batch = tables[i:i + FRESHNESS_BATCH_SIZE]
        meta = {f"{db}.{table}": (cadence, auto) for db, table, _, cadence, auto in batch}
        union_sql = " UNION ALL ".join(
            f"SELECT '{db}.{table}' AS k, toDateTime64(max(`{col}`), 3) AS mx, count() AS cnt, "
            f"uniqExactIf(toDate(`{col}`), `{col}` >= now() - INTERVAL 21 DAY) AS days21 "
            f"FROM `{db}`.`{table}`"
            for db, table, col, _, _ in batch
        )
        try:
            result = ch_client.query(union_sql)
            for key, last_write, row_count, days21 in result.result_rows:
                db, table = key.split(".", 1)
                configured, auto = meta[key]
                cadence = _effective_cadence(configured, days21, auto)
                status, last_write = _freshness_status(last_write, cadence)
                rows.append((db, table, last_write, cadence, row_count, None, status, NOW))
        except Exception as e:
            log.warning("Freshness batch query failed (%d tables), falling back per-table: %s",
                        len(batch), e)
            for db, table, col, configured, auto in batch:
                try:
                    result = ch_client.query(
                        f"SELECT toDateTime64(max(`{col}`), 3), count(), "
                        f"uniqExactIf(toDate(`{col}`), `{col}` >= now() - INTERVAL 21 DAY) "
                        f"FROM `{db}`.`{table}`"
                    )
                    last_write, row_count, days21 = result.result_rows[0]
                    cadence = _effective_cadence(configured, days21, auto)
                    status, last_write = _freshness_status(last_write, cadence)
                    rows.append((db, table, last_write, cadence, row_count, None, status, NOW))
                except Exception as e2:
                    log.warning("Freshness check failed for %s.%s: %s", db, table, e2)
                    rows.append((db, table, None, configured, None, None, "dead", NOW))

    if rows:
        execute_values(
            pg_cur,
            """INSERT INTO control_tower.data_freshness
               (database_name, table_name, last_write_at, expected_cadence_minutes,
                row_count_snapshot, row_count_delta, freshness_status, checked_at)
               VALUES %s""",
            rows,
        )
        log.info("Wrote %d data_freshness rows", len(rows))


# ─── Third-party API health from Cloud Logging ───────────────────────────────

def collect_api_health(pg_cur):
    log.info("Querying Cloud Logging for API health signals across %s...", MONITORED_PROJECTS)
    rows = []

    window_start_str = WINDOW_START.strftime("%Y-%m-%dT%H:%M:%SZ")
    window_end_str = NOW.strftime("%Y-%m-%dT%H:%M:%SZ")

    log_clients = {p: gcp_logging.Client(project=p) for p in MONITORED_PROJECTS}
    for provider, base_filter in API_LOG_FILTERS.items():
        full_filter = (
            f'{base_filter} '
            f'AND timestamp>="{window_start_str}" '
            f'AND timestamp<="{window_end_str}"'
        )
        total_errors = 0
        any_ok = False
        for project, log_client in log_clients.items():
            try:
                entries = list(log_client.list_entries(
                    filter_=full_filter,
                    max_results=500,
                    order_by=gcp_logging.DESCENDING,
                ))
                total_errors += len(entries)
                any_ok = True
            except Exception as e:
                log.warning("[%s] Cloud Logging query failed for %s: %s", project, provider, e)
        if any_ok:
            rows.append((
                provider, None, WINDOW_START, NOW,
                None, total_errors,
                None, None,  # rate and latency calculated below
                "cloud_logging", NOW,
            ))

    if rows:
        execute_values(
            pg_cur,
            """INSERT INTO control_tower.third_party_api_health
               (provider, operation, window_start, window_end, call_count_estimate,
                error_count, error_rate_pct, avg_latency_ms_estimate, source, collected_at)
               VALUES %s""",
            rows,
        )
        log.info("Wrote %d third_party_api_health rows", len(rows))


# ─── Main collection loop ────────────────────────────────────────────────────

def _job_duration_baselines(pg_cur):
    """Each job's own 14-day p95 duration, keyed by (gcp_project, service_name, region),
    used as the "how long does this job normally take" yardstick for stuck-run detection."""
    pg_cur.execute("""
        SELECT gcp_project, service_name, region,
               percentile_cont(0.95) WITHIN GROUP (ORDER BY job_duration_ms)
        FROM control_tower.service_health
        WHERE platform = 'cloud_run_job' AND job_duration_ms IS NOT NULL
          AND job_status NOT IN ('running', 'stuck')
          AND collected_at >= NOW() - INTERVAL '14 days'
        GROUP BY gcp_project, service_name, region
    """)
    return {(r[0], r[1], r[2]): r[3] for r in pg_cur.fetchall()}


def _write_service_health_rows(pg_cur, rows):
    if not rows:
        return
    execute_values(
        pg_cur,
        """INSERT INTO control_tower.service_health (
            gcp_project, service_name, platform, region, collected_at,
            request_count, error_count, error_rate_pct,
            p50_latency_ms, p95_latency_ms, p99_latency_ms,
            instance_count, job_exit_code, job_duration_ms, job_status,
            job_last_execution_at,
            cpu_utilization_pct, memory_utilization_pct, disk_utilization_pct,
            ec2_instance_id, ec2_instance_state,
            error_log_count, bad_endpoints
        ) VALUES %s
        ON CONFLICT (gcp_project, service_name, platform, region, collected_at) DO UPDATE SET
            request_count = EXCLUDED.request_count,
            error_count = EXCLUDED.error_count,
            error_rate_pct = EXCLUDED.error_rate_pct,
            p50_latency_ms = EXCLUDED.p50_latency_ms,
            p95_latency_ms = EXCLUDED.p95_latency_ms,
            p99_latency_ms = EXCLUDED.p99_latency_ms,
            instance_count = EXCLUDED.instance_count,
            job_exit_code = EXCLUDED.job_exit_code,
            job_duration_ms = EXCLUDED.job_duration_ms,
            job_status = EXCLUDED.job_status,
            job_last_execution_at = EXCLUDED.job_last_execution_at,
            error_log_count = EXCLUDED.error_log_count,
            bad_endpoints = EXCLUDED.bad_endpoints""",
        rows,
    )


# Flush + commit after this many services rather than once at the very end.
# Each cloud_run_service now makes an extra Cloud Logging call (_service_log_signals)
# on top of the existing Monitoring calls, so the full loop can comfortably exceed
# this instance's 60s idle_in_transaction_session_timeout before a single end-of-loop
# write ever touches the DB — killing the connection (seen in production: repeated
# "server closed the connection unexpectedly" on the final execute_values). Committing
# every few services keeps the gap between DB touches well under that limit.
_SERVICE_HEALTH_FLUSH_EVERY = 5


def collect_service_health(pg, pg_cur, services):
    monitoring_client = monitoring_v3.MetricServiceClient()
    executions_client = run_v2.ExecutionsClient()
    log_clients = {p: gcp_logging.Client(project=p) for p in MONITORED_PROJECTS}
    duration_baselines = _job_duration_baselines(pg_cur)
    rows = []
    total_written = 0

    for i, svc in enumerate(services):
        gcp_project = svc["gcp_project"]
        service_name = svc["service_name"]
        platform = svc["platform"]
        region = svc["region"]
        log.info("Collecting [%s] %s (%s, %s)", gcp_project, service_name, platform, region)

        if platform == "cloud_run_service":
            log_client = log_clients.get(gcp_project) or gcp_logging.Client(project=gcp_project)
            metrics = fetch_run_service_metrics(
                monitoring_client, gcp_project, service_name, region, log_client)
        elif platform == "cloud_run_job":
            metrics = fetch_run_job_metrics(
                executions_client, gcp_project, service_name, region,
                duration_baselines.get((gcp_project, service_name, region)))
        else:
            continue

        bad_endpoints = metrics.get("bad_endpoints")
        rows.append((
            gcp_project, service_name, platform, region, NOW,
            metrics.get("request_count"),
            metrics.get("error_count"),
            metrics.get("error_rate_pct"),
            metrics.get("p50_latency_ms"),
            metrics.get("p95_latency_ms"),
            metrics.get("p99_latency_ms"),
            metrics.get("instance_count"),
            metrics.get("job_exit_code"),
            metrics.get("job_duration_ms"),
            metrics.get("job_status"),
            metrics.get("job_last_execution_at"),
            None, None, None, None, None,  # cpu/mem/disk/ec2 fields (GCP-only)
            metrics.get("error_log_count"),
            json.dumps(bad_endpoints) if bad_endpoints is not None else None,
        ))

        if len(rows) >= _SERVICE_HEALTH_FLUSH_EVERY or i == len(services) - 1:
            _write_service_health_rows(pg_cur, rows)
            pg.commit()
            total_written += len(rows)
            rows = []

    log.info("Upserted %d service_health rows", total_written)


def ensure_multi_project_schema(pg_cur):
    """Idempotent migration 023 guard: ensures gcp_project columns and composite
    (gcp_project, name, platform, region) unique constraints exist before discovery."""
    pg_cur.execute("""
        ALTER TABLE control_tower.registered_services
            ADD COLUMN IF NOT EXISTS gcp_project TEXT NOT NULL DEFAULT '';
        UPDATE control_tower.registered_services
            SET gcp_project = 'seoai-479305'
            WHERE cloud = 'gcp' AND gcp_project = '';
        ALTER TABLE control_tower.registered_services
            DROP CONSTRAINT IF EXISTS registered_services_service_name_key;
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = 'registered_services_project_name_platform_region_key'
            ) THEN
                ALTER TABLE control_tower.registered_services
                    ADD CONSTRAINT registered_services_project_name_platform_region_key
                    UNIQUE (gcp_project, service_name, platform, region);
            END IF;
        END $$;

        ALTER TABLE control_tower.service_health
            ADD COLUMN IF NOT EXISTS gcp_project TEXT NOT NULL DEFAULT '';
        UPDATE control_tower.service_health
            SET gcp_project = 'seoai-479305'
            WHERE platform IN ('cloud_run_service', 'cloud_run_job') AND gcp_project = '';
        ALTER TABLE control_tower.service_health
            DROP CONSTRAINT IF EXISTS service_health_service_name_collected_at_key;
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = 'service_health_project_name_platform_region_collected_key'
            ) THEN
                ALTER TABLE control_tower.service_health
                    ADD CONSTRAINT service_health_project_name_platform_region_collected_key
                    UNIQUE (gcp_project, service_name, platform, region, collected_at);
            END IF;
        END $$;
        CREATE INDEX IF NOT EXISTS idx_service_health_proj_svc_reg_collected
            ON control_tower.service_health (gcp_project, service_name, region, collected_at DESC);

        ALTER TABLE control_tower.scheduler_jobs
            ADD COLUMN IF NOT EXISTS gcp_project TEXT NOT NULL DEFAULT '';
        UPDATE control_tower.scheduler_jobs
            SET gcp_project = 'seoai-479305'
            WHERE gcp_project = '';
        ALTER TABLE control_tower.scheduler_jobs
            DROP CONSTRAINT IF EXISTS scheduler_jobs_scheduler_name_key;
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = 'scheduler_jobs_project_name_region_key'
            ) THEN
                ALTER TABLE control_tower.scheduler_jobs
                    ADD CONSTRAINT scheduler_jobs_project_name_region_key
                    UNIQUE (gcp_project, scheduler_name, region);
            END IF;
        END $$;
    """)


def main():
    log.info("GCP Collector starting. Projects: %s | Window: %s → %s",
             MONITORED_PROJECTS, WINDOW_START, NOW)

    pg = pg_connect()
    ch = ch_connect()

    try:
        with pg.cursor() as cur:
            # 0. Ensure migration 023 (multi-project + multi-region keys) is applied
            ensure_multi_project_schema(cur)
            pg.commit()

            # 1. Auto-discover FIRST so newly created, moved (e.g. us-central1 -> asia-south1),
            # or deleted services/jobs are reconciled immediately before metrics collection.
            auto_discover(cur)
            pg.commit()

            # 2. Read active GCP services/jobs for monitored projects
            cur.execute(
                """SELECT gcp_project, service_name, platform, region
                   FROM control_tower.registered_services
                   WHERE active = true AND cloud = 'gcp'
                     AND gcp_project = ANY(%s)""",
                (MONITORED_PROJECTS,),
            )
            services = [
                {"gcp_project": r[0], "service_name": r[1], "platform": r[2], "region": r[3]}
                for r in cur.fetchall()
            ]
            log.info("Monitoring %d active GCP services/jobs across %s",
                     len(services), MONITORED_PROJECTS)
            # Commit (closes this SELECT's transaction) before each phase below —
            # phases spend minutes making external API calls with no DB activity in
            # between, and idle_in_transaction_session_timeout=60s on this instance
            # kills the connection if that gap happens inside a still-open transaction.
            pg.commit()

            # 3. Collect service health metrics (commits internally every few
            # services — see _SERVICE_HEALTH_FLUSH_EVERY)
            collect_service_health(pg, cur, services)

            # 4. Poll status pages
            poll_status_pages(cur)
            check_brightdata(cur)
            check_capsolver(cur)
            check_hiker(cur)
            check_gemini(cur)
            check_anthropic(cur)
            check_openai_keys(cur)
            pg.commit()

            # 4b. Cloud Scheduler jobs (all targets, all regions, all monitored projects)
            collect_scheduler_status(cur)
            pg.commit()

            # 4c. Flag jobs whose own schedule says they should have run again by now
            detect_missed_schedules(cur)
            pg.commit()

            # 5. Data freshness: auto-discover PeerDB tables, then check all watched
            auto_discover_watched_tables(cur, ch)
            check_data_freshness(cur, ch)
            pg.commit()

            # 6. API health from Cloud Logging
            collect_api_health(cur)
            pg.commit()
            log.info("All data committed to PostgreSQL.")

    except Exception as e:
        pg.rollback()
        log.error("Collector failed: %s", e)
        raise
    finally:
        pg.close()
        ch.close()

    # 7. Ping healthchecks.io (only on success — must be last)
    if HEALTHCHECK_URL:
        try:
            requests.get(HEALTHCHECK_URL, timeout=10)
            log.info("Healthcheck ping sent.")
        except Exception as e:
            log.warning("Healthcheck ping failed: %s", e)

    log.info("GCP Collector complete.")


if __name__ == "__main__":
    main()
