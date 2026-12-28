#!/usr/bin/env python3
"""On-demand stepped load tester for Colorado Bike Map (production & local).

Zero third-party dependencies (Python 3 standard library only). Designed to be run
from a developer workstation on LAN/Tailnet against https://bike.lockdev.com (or
against http://localhost:8081 for local testing).

Key features:
  - Pre-flight /api/health verification (prints engine, node/edge counts, readiness)
  - Stepped concurrency ramp (default: 1,2,4,8,12,16) matching production's
    1.5 vCPU / 8-thread Gunicorn / 0.5 vCPU PocketBase architecture
  - Realistic Front Range short, medium, and long multi-waypoint routes (plus
    optional mixed autocomplete/config workload)
  - Automatic safety circuit breaker (aborts remaining steps on high error rate
    or high p95 latency unless --no-abort is specified)
  - Tags every request with X-Client-Session-Id (loadtest-...) so synthetic
    route_analytics_events / place_search_events rows can be cleanly purged
    from PocketBase afterward
  - Optional --json-out report for before/after performance comparisons

Examples:
  # Default stepped production run (through Cloudflare/VPS Traefik; tests edge rate limits)
  python3 tools/load_test.py

  # Direct to VM 110 over LAN (bypasses Cloudflare/VPS per-IP 429 rate limit)
  python3 tools/load_test.py --target prod-direct --cleanup-prod

  # Direct to VM 110 over Tailscale from away
  python3 tools/load_test.py --target prod --connect-to 100.97.153.78

  # Short routes only (isolates HTTP + PocketBase analytics overhead)
  python3 tools/load_test.py --target prod-direct --profile route-short --steps 1,2,4,8,16 --duration 15

  # Heavy cross-corridor / multi-waypoint routes (maximizes Rust A* CPU)
  python3 tools/load_test.py --target prod-direct --profile route-long --steps 1,2,4,8 --duration 20

  # Mixed realistic traffic and save JSON report
  python3 tools/load_test.py --target prod-direct --profile mixed --json-out /tmp/prod_load_report.json

  # Target local Docker stack instead of production
  python3 tools/load_test.py --target local --steps 1,4,8 --duration 10
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import datetime
import http.client
import json
import math
import random
import shlex
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from typing import Any


TARGET_URLS = {
    "prod": "https://bike.lockdev.com",
    "prod-direct": "https://bike.lockdev.com",
    "local": "http://localhost:8081",
    "local-direct": "http://localhost:3001",
}

TARGET_CONNECT_TO = {
    "prod-direct": "192.168.1.46",
}

PROD_SSH_HOST = "appsadmin@192.168.1.46"
PROD_SSH_ALIAS = "lockdev-apps"
PROD_PB_DB = "/srv/lockdev-apps/data/colorado-bike-map/pocketbase/data.db"

# Verified Front Range routes drawn from backend/golden_routes.py so snapping
# and pathfinding succeed reliably across the unified Front Range graph.
SHORT_ROUTES: list[dict[str, Any]] = [
    {
        "label": "short:sheridan-underpass",
        "start_lat": 39.9219,
        "start_lon": -105.0598,
        "end_lat": 39.9218,
        "end_lon": -105.0468,
    },
    {
        "label": "short:boulder-nobo-iris",
        "start_lat": 40.028446,
        "start_lon": -105.281088,
        "end_lat": 40.038662,
        "end_lon": -105.263852,
    },
    {
        "label": "short:mccaslin-superior",
        "start_lat": 39.9460,
        "start_lon": -105.1740,
        "end_lat": 39.9460,
        "end_lon": -105.1540,
    },
    {
        "label": "short:us287-broomfield",
        "start_lat": 39.9360,
        "start_lon": -105.1050,
        "end_lat": 39.9360,
        "end_lon": -105.0780,
    },
]

MEDIUM_ROUTES: list[dict[str, Any]] = [
    {
        "label": "medium:boulder-chautauqua",
        "start_lat": 40.0280,
        "start_lon": -105.280296,
        "end_lat": 39.99875,
        "end_lon": -105.2798,
    },
    {
        "label": "medium:big-dry-creek",
        "start_lat": 39.8880,
        "start_lon": -105.0720,
        "end_lat": 39.9272,
        "end_lon": -105.0099,
    },
    {
        "label": "medium:south-boulder-louisville",
        "start_lat": 39.9850,
        "start_lon": -105.2350,
        "end_lat": 39.9780,
        "end_lon": -105.1325,
    },
    {
        "label": "medium:lafayette-erie",
        "start_lat": 39.9945,
        "start_lon": -105.0895,
        "end_lat": 40.0503,
        "end_lon": -105.0500,
    },
]

LONG_ROUTES: list[dict[str, Any]] = [
    {
        "label": "long:us36-boulder-broomfield",
        "start_lat": 40.0085,
        "start_lon": -105.2435,
        "end_lat": 39.9270,
        "end_lon": -105.0800,
        "waypoints": [
            {"lat": 39.963, "lon": -105.166, "name": "", "kind": "via"},
            {"lat": 39.946, "lon": -105.125, "name": "", "kind": "via"},
        ],
    },
    {
        "label": "long:boulder-louisville-lafayette",
        "start_lat": 39.9985,
        "start_lon": -105.2470,
        "end_lat": 39.9945,
        "end_lon": -105.0895,
        "waypoints": [
            {"lat": 39.9745, "lon": -105.1675, "name": "", "kind": "via"},
            {"lat": 39.9780, "lon": -105.1325, "name": "", "kind": "via"},
        ],
    },
    {
        "label": "long:boulder-b180-loop",
        "start_lat": 40.030,
        "start_lon": -105.234,
        "end_lat": 40.030,
        "end_lon": -105.234,
        "waypoints": [
            {"lat": 40.040, "lon": -105.265, "name": "", "kind": "via"},
            {"lat": 40.015, "lon": -105.292, "name": "", "kind": "via"},
            {"lat": 39.998, "lon": -105.263, "name": "", "kind": "via"},
        ],
    },
    {
        "label": "long:boulder-b360-loop",
        "start_lat": 40.030,
        "start_lon": -105.234,
        "end_lat": 40.030,
        "end_lon": -105.234,
        "waypoints": [
            {"lat": 40.060, "lon": -105.275, "name": "", "kind": "via"},
            {"lat": 39.998, "lon": -105.283, "name": "", "kind": "via"},
            {"lat": 39.970, "lon": -105.245, "name": "", "kind": "via"},
            {"lat": 40.045, "lon": -105.210, "name": "", "kind": "via"},
        ],
    },
]

WEIGHT_VARIANTS: list[dict[str, float] | None] = [
    None,  # server defaults
    {"separated_path": 0.1, "offstreet_multiuse": 0.3},  # trail-preferring
    {"residential": 0.9, "busy_with_lane": 2.5, "stress_high": 4.0},  # commuter-ish
]

AUTOCOMPLETE_QUERIES: list[str] = [
    "chautauqua",
    "valmont",
    "broomfield commons",
    "boulder creek",
    "coal creek",
    "north boulder park",
    "pearl",
    "standley lake",
]


@dataclass
class RequestSample:
    bucket: str
    method: str
    path: str
    status: str  # HTTP status string like "200", "504", or "timeout"/"conn_error"
    ok: bool
    latency_ms: float
    response_bytes: int
    error_detail: str | None = None


@dataclass
class StepResult:
    concurrency: int
    elapsed_seconds: float
    samples: list[RequestSample] = field(default_factory=list)
    aborted_reason: str | None = None

    @property
    def total(self) -> int:
        return len(self.samples)

    @property
    def ok_count(self) -> int:
        return sum(1 for s in self.samples if s.ok)

    @property
    def error_count(self) -> int:
        return self.total - self.ok_count

    @property
    def error_rate(self) -> float:
        return (self.error_count / self.total) if self.total else 0.0

    @property
    def rps(self) -> float:
        return (self.total / self.elapsed_seconds) if self.elapsed_seconds > 0 else 0.0

    @property
    def ok_rps(self) -> float:
        return (self.ok_count / self.elapsed_seconds) if self.elapsed_seconds > 0 else 0.0

    def status_counts(self) -> dict[str, int]:
        counts: collections.Counter[str] = collections.Counter(s.status for s in self.samples)
        return dict(sorted(counts.items()))

    def latency_summary(self, ok_only: bool = True) -> dict[str, float]:
        vals = sorted(s.latency_ms for s in self.samples if (s.ok or not ok_only))
        if not vals:
            vals = sorted(s.latency_ms for s in self.samples)
        if not vals:
            return {"min": 0.0, "p50": 0.0, "p95": 0.0, "p99": 0.0, "max": 0.0, "mean": 0.0}
        return {
            "min": vals[0],
            "p50": percentile(vals, 50),
            "p95": percentile(vals, 95),
            "p99": percentile(vals, 99),
            "max": vals[-1],
            "mean": sum(vals) / len(vals),
        }

    def bucket_summaries(self) -> dict[str, dict[str, Any]]:
        grouped: dict[str, list[RequestSample]] = collections.defaultdict(list)
        for s in self.samples:
            grouped[s.bucket].append(s)
        out: dict[str, dict[str, Any]] = {}
        for bucket in sorted(grouped):
            items = grouped[bucket]
            ok_items = [s for s in items if s.ok]
            lat_vals = sorted(s.latency_ms for s in (ok_items or items))
            out[bucket] = {
                "total": len(items),
                "ok": len(ok_items),
                "errors": len(items) - len(ok_items),
                "p50_ms": round(percentile(lat_vals, 50), 1) if lat_vals else 0.0,
                "p95_ms": round(percentile(lat_vals, 95), 1) if lat_vals else 0.0,
                "max_ms": round(lat_vals[-1], 1) if lat_vals else 0.0,
            }
        return out

    def to_dict(self) -> dict[str, Any]:
        lat = self.latency_summary(ok_only=True)
        return {
            "concurrency": self.concurrency,
            "elapsed_seconds": round(self.elapsed_seconds, 3),
            "total_requests": self.total,
            "ok_requests": self.ok_count,
            "error_requests": self.error_count,
            "error_rate": round(self.error_rate, 4),
            "rps": round(self.rps, 2),
            "ok_rps": round(self.ok_rps, 2),
            "latency_ms": {k: round(v, 1) for k, v in lat.items()},
            "status_counts": self.status_counts(),
            "buckets": self.bucket_summaries(),
            "aborted_reason": self.aborted_reason,
        }


def percentile(sorted_values: list[float], pct: float) -> float:
    """Linear-interpolated percentile over an already-sorted non-empty list."""
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (pct / 100.0) * (len(sorted_values) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return sorted_values[lo]
    frac = rank - lo
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * frac


def parse_steps(raw: str) -> list[int]:
    steps: list[int] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        val = int(part)
        if val <= 0:
            raise ValueError(f"Concurrency step must be > 0, got {val}")
        steps.append(val)
    if not steps:
        raise ValueError("At least one concurrency step is required")
    return steps


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection that dials `connect_host` while keeping `Host` header for `host`."""

    def __init__(self, host: str, port: int, connect_host: str, **kwargs: Any) -> None:
        super().__init__(host, port, **kwargs)
        self._connect_host = connect_host

    def connect(self) -> None:
        self.sock = socket.create_connection(
            (self._connect_host, self.port),
            self.timeout,
            self.source_address,
        )
        if self._tunnel_host:
            self._tunnel()


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection that dials `connect_host` while validating TLS SNI for `host`."""

    def __init__(self, host: str, port: int, connect_host: str, **kwargs: Any) -> None:
        super().__init__(host, port, **kwargs)
        self._connect_host = connect_host

    def connect(self) -> None:
        raw_sock = socket.create_connection(
            (self._connect_host, self.port),
            self.timeout,
            self.source_address,
        )
        if self._tunnel_host:
            self.sock = raw_sock
            self._tunnel()
            server_hostname = self._tunnel_host
        else:
            server_hostname = self.host
        self.sock = self._context.wrap_socket(raw_sock, server_hostname=server_hostname)


class HttpWorkerClient:
    """Thread-local HTTP/HTTPS client with optional keep-alive reuse and IP pinning."""

    def __init__(
        self,
        base_url: str,
        timeout: float,
        keep_alive: bool = True,
        insecure_tls: bool = False,
        connect_to: str | None = None,
    ) -> None:
        parsed = urllib.parse.urlsplit(base_url)
        if parsed.scheme not in ("http", "https"):
            raise ValueError(f"Unsupported URL scheme: {parsed.scheme!r}")
        self.scheme = parsed.scheme
        self.host = parsed.hostname or ""
        if not self.host:
            raise ValueError(f"Missing host in base URL: {base_url!r}")
        self.port = parsed.port or (443 if self.scheme == "https" else 80)
        self.base_path = parsed.path.rstrip("/")
        self.timeout = timeout
        self.keep_alive = keep_alive
        self.connect_to = connect_to
        self._ssl_ctx: ssl.SSLContext | None = None
        if self.scheme == "https":
            if insecure_tls:
                self._ssl_ctx = ssl._create_unverified_context()
            else:
                self._ssl_ctx = ssl.create_default_context()
        self._conn: http.client.HTTPConnection | None = None

    def _connect(self) -> http.client.HTTPConnection:
        if self.scheme == "https":
            if self.connect_to:
                return _PinnedHTTPSConnection(
                    self.host,
                    self.port,
                    connect_host=self.connect_to,
                    timeout=self.timeout,
                    context=self._ssl_ctx,
                )
            return http.client.HTTPSConnection(
                self.host,
                self.port,
                timeout=self.timeout,
                context=self._ssl_ctx,
            )
        if self.connect_to:
            return _PinnedHTTPConnection(
                self.host,
                self.port,
                connect_host=self.connect_to,
                timeout=self.timeout,
            )
        return http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, bytes]:
        full_path = f"{self.base_path}{path}"
        req_headers = dict(headers or {})
        req_headers.setdefault("Connection", "keep-alive" if self.keep_alive else "close")

        # Retry once transparently if an idle keep-alive socket was closed by nginx/Traefik.
        for attempt in range(2):
            reused = self._conn is not None
            if self._conn is None:
                self._conn = self._connect()
            try:
                self._conn.request(method, full_path, body=body, headers=req_headers)
                resp = self._conn.getresponse()
                data = resp.read()
                status = resp.status
                if not self.keep_alive or resp.will_close:
                    self.close()
                return status, data
            except (http.client.RemoteDisconnected, http.client.CannotSendRequest, BrokenPipeError, ConnectionResetError):
                self.close()
                if reused and attempt == 0:
                    continue
                raise
            except Exception:
                self.close()
                raise
        raise RuntimeError("Unreachable")


def build_request_spec(profile: str, rng: random.Random, session_id: str) -> tuple[str, str, str, bytes | None, dict[str, str]]:
    """Return (bucket, method, path, body_bytes, headers) for a single synthetic request."""
    headers = {
        "User-Agent": "colorado-bike-map-loadtest/1.0",
        "X-Client-Source": "backend",
        "X-Client-Session-Id": session_id,
        "X-Client-Event-Id": f"lt-{uuid.uuid4().hex[:12]}",
    }

    if profile == "route-short":
        return _make_route_spec(SHORT_ROUTES, "route:short", rng, headers)
    if profile == "route-long":
        return _make_route_spec(LONG_ROUTES, "route:long", rng, headers)
    if profile == "route":
        roll = rng.random()
        if roll < 0.35:
            return _make_route_spec(SHORT_ROUTES, "route:short", rng, headers)
        if roll < 0.70:
            return _make_route_spec(MEDIUM_ROUTES, "route:medium", rng, headers)
        return _make_route_spec(LONG_ROUTES, "route:long", rng, headers)
    if profile == "mixed":
        roll = rng.random()
        if roll < 0.25:
            return _make_route_spec(SHORT_ROUTES, "route:short", rng, headers)
        if roll < 0.45:
            return _make_route_spec(MEDIUM_ROUTES, "route:medium", rng, headers)
        if roll < 0.65:
            return _make_route_spec(LONG_ROUTES, "route:long", rng, headers)
        if roll < 0.85:
            q = urllib.parse.quote(rng.choice(AUTOCOMPLETE_QUERIES))
            return ("autocomplete", "GET", f"/api/autocomplete?q={q}&limit=8", None, headers)
        if roll < 0.95:
            return ("config", "GET", "/api/config", None, headers)
        return ("playgrounds", "GET", "/api/playgrounds?region=boulder", None, headers)

    raise ValueError(f"Unknown profile: {profile!r}")


def _make_route_spec(
    pool: list[dict[str, Any]],
    bucket: str,
    rng: random.Random,
    headers: dict[str, str],
) -> tuple[str, str, str, bytes, dict[str, str]]:
    route = rng.choice(pool)
    payload: dict[str, Any] = {
        "start_lat": route["start_lat"],
        "start_lon": route["start_lon"],
        "end_lat": route["end_lat"],
        "end_lon": route["end_lon"],
        "route_type": "dynamic",
    }
    if route.get("waypoints"):
        payload["waypoints"] = route["waypoints"]
    weights = rng.choice(WEIGHT_VARIANTS)
    if weights is not None:
        payload["weights"] = weights
    req_headers = {**headers, "Content-Type": "application/json"}
    return (bucket, "POST", "/api/route", json.dumps(payload).encode("utf-8"), req_headers)


def preflight_health(
    base_url: str,
    timeout: float,
    insecure_tls: bool = False,
    connect_to: str | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Call GET /api/health and return (ok, info_dict)."""
    client = HttpWorkerClient(
        base_url,
        timeout=timeout,
        keep_alive=False,
        insecure_tls=insecure_tls,
        connect_to=connect_to,
    )
    started = time.perf_counter()
    try:
        status, data = client.request("GET", "/api/health")
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        parsed: dict[str, Any] = {}
        try:
            parsed = json.loads(data.decode("utf-8"))
        except Exception:
            parsed = {"raw": data[:200].decode("utf-8", errors="replace")}
        graph = parsed.get("graph") if isinstance(parsed, dict) else {}
        info = {
            "http_status": status,
            "latency_ms": round(elapsed_ms, 1),
            "status": parsed.get("status") if isinstance(parsed, dict) else None,
            "engine": graph.get("engine") if isinstance(graph, dict) else None,
            "nodes": graph.get("nodes") if isinstance(graph, dict) else None,
            "edges": graph.get("edges") if isinstance(graph, dict) else None,
            "unified_routing": parsed.get("unified_routing") if isinstance(parsed, dict) else None,
        }
        return (status == 200 and info.get("status") == "ok"), info
    except Exception as exc:
        return False, {"error": f"{type(exc).__name__}: {exc}"}
    finally:
        client.close()


def run_step(
    base_url: str,
    concurrency: int,
    profile: str,
    session_id: str,
    duration_seconds: float | None,
    requests_per_step: int | None,
    timeout: float,
    keep_alive: bool,
    insecure_tls: bool,
    seed: int,
    connect_to: str | None = None,
) -> StepResult:
    """Execute one concurrency step using `concurrency` worker threads."""
    samples: list[RequestSample] = []
    samples_lock = threading.Lock()
    stop_event = threading.Event()

    remaining_lock = threading.Lock()
    remaining_budget = requests_per_step if requests_per_step is not None else -1

    def claim_request() -> bool:
        nonlocal remaining_budget
        if stop_event.is_set():
            return False
        if remaining_budget < 0:
            return True
        with remaining_lock:
            if remaining_budget <= 0:
                return False
            remaining_budget -= 1
            return True

    def worker(worker_idx: int) -> None:
        rng = random.Random(seed + worker_idx * 7919 + concurrency * 101)
        client = HttpWorkerClient(
            base_url=base_url,
            timeout=timeout,
            keep_alive=keep_alive,
            insecure_tls=insecure_tls,
            connect_to=connect_to,
        )
        local_samples: list[RequestSample] = []
        try:
            while claim_request():
                bucket, method, path, body, headers = build_request_spec(profile, rng, session_id)
                t0 = time.perf_counter()
                try:
                    status_code, data = client.request(method, path, body=body, headers=headers)
                    dt_ms = (time.perf_counter() - t0) * 1000.0
                    ok = 200 <= status_code < 300
                    err_detail = None
                    if ok and path == "/api/route":
                        # Sanity-check that /api/route returned segments
                        try:
                            parsed = json.loads(data)
                            if not isinstance(parsed.get("segments"), list) or not parsed["segments"]:
                                ok = False
                                err_detail = "empty_segments"
                        except Exception:
                            ok = False
                            err_detail = "invalid_json"
                    elif not ok:
                        err_detail = data[:160].decode("utf-8", errors="replace").strip()
                    local_samples.append(
                        RequestSample(
                            bucket=bucket,
                            method=method,
                            path=path,
                            status=str(status_code),
                            ok=ok,
                            latency_ms=dt_ms,
                            response_bytes=len(data),
                            error_detail=err_detail,
                        )
                    )
                except TimeoutError:
                    dt_ms = (time.perf_counter() - t0) * 1000.0
                    local_samples.append(
                        RequestSample(
                            bucket=bucket,
                            method=method,
                            path=path,
                            status="timeout",
                            ok=False,
                            latency_ms=dt_ms,
                            response_bytes=0,
                            error_detail=f"timeout>{timeout}s",
                        )
                    )
                except Exception as exc:
                    dt_ms = (time.perf_counter() - t0) * 1000.0
                    status_label = "timeout" if "timed out" in str(exc).lower() else type(exc).__name__
                    local_samples.append(
                        RequestSample(
                            bucket=bucket,
                            method=method,
                            path=path,
                            status=status_label,
                            ok=False,
                            latency_ms=dt_ms,
                            response_bytes=0,
                            error_detail=str(exc)[:160],
                        )
                    )
        finally:
            client.close()
            with samples_lock:
                samples.extend(local_samples)

    started = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = [pool.submit(worker, i) for i in range(concurrency)]
        if duration_seconds is not None:
            deadline = started + duration_seconds
            while time.perf_counter() < deadline:
                if all(f.done() for f in futures):
                    break
                time.sleep(min(0.05, max(0.0, deadline - time.perf_counter())))
            stop_event.set()
        for f in futures:
            f.result()
    elapsed = time.perf_counter() - started
    return StepResult(concurrency=concurrency, elapsed_seconds=elapsed, samples=samples)


def check_circuit_breaker(
    step: StepResult,
    max_error_rate: float,
    max_p95_ms: float,
) -> str | None:
    if step.total == 0:
        return "zero requests completed"
    if step.error_rate > max_error_rate:
        return f"error rate {step.error_rate * 100:.1f}% exceeded limit {max_error_rate * 100:.1f}%"
    p95 = step.latency_summary(ok_only=False)["p95"]
    if max_p95_ms > 0 and p95 > max_p95_ms:
        return f"p95 latency {p95:.0f}ms exceeded limit {max_p95_ms:.0f}ms"
    return None


def analyze_capacity(results: list[StepResult], max_error_rate: float) -> dict[str, Any]:
    """Summarize observed peak throughput, knee concurrency, and clean ceiling."""
    if not results:
        return {}
    clean_steps = [r for r in results if r.total > 0 and r.error_rate <= max_error_rate]
    peak_step = max(clean_steps or results, key=lambda r: r.ok_rps)
    baseline = results[0]
    baseline_p50 = baseline.latency_summary()["p50"]

    knee_concurrency = peak_step.concurrency
    for r in clean_steps:
        if baseline_p50 > 0 and r.latency_summary()["p50"] > baseline_p50 * 2.5:
            knee_concurrency = r.concurrency
            break

    return {
        "peak_ok_rps": round(peak_step.ok_rps, 2),
        "peak_ok_rps_at_concurrency": peak_step.concurrency,
        "highest_clean_concurrency": max((r.concurrency for r in clean_steps), default=0),
        "latency_knee_concurrency": knee_concurrency,
        "baseline_p50_ms": round(baseline_p50, 1),
    }


def format_step_row(step: StepResult) -> str:
    lat = step.latency_summary(ok_only=True)
    statuses = " ".join(f"{k}:{v}" for k, v in step.status_counts().items())
    return (
        f"{step.concurrency:>4d} | {step.total:>5d} | {step.ok_count:>5d} | {step.error_count:>4d} "
        f"| {step.ok_rps:>7.2f} | {lat['p50']:>7.0f} | {lat['p95']:>7.0f} | {lat['p99']:>7.0f} "
        f"| {lat['max']:>7.0f} | {statuses}"
    )


def print_summary_table(results: list[StepResult]) -> None:
    header = (
        f"{'Conc':>4} | {'Total':>5} | {'OK':>5} | {'Err':>4} "
        f"| {'OK r/s':>7} | {'p50 ms':>7} | {'p95 ms':>7} | {'p99 ms':>7} "
        f"| {'max ms':>7} | Statuses"
    )
    print("\n" + header)
    print("-" * max(len(header) + 12, 96))
    for step in results:
        print(format_step_row(step))


def print_bucket_breakdown(results: list[StepResult]) -> None:
    all_samples = [s for r in results for s in r.samples]
    if not all_samples:
        return
    combined = StepResult(concurrency=0, elapsed_seconds=1.0, samples=all_samples)
    buckets = combined.bucket_summaries()
    print("\nLatency by workload bucket (across all steps):")
    print(f"  {'Bucket':<18} {'Total':>6} {'OK':>6} {'Err':>5} {'p50 ms':>8} {'p95 ms':>8} {'max ms':>8}")
    for name, stats in buckets.items():
        print(
            f"  {name:<18} {stats['total']:>6d} {stats['ok']:>6d} {stats['errors']:>5d} "
            f"{stats['p50_ms']:>8.1f} {stats['p95_ms']:>8.1f} {stats['max_ms']:>8.1f}"
        )


def is_local_url(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return host in {"localhost", "127.0.0.1", "::1"}


def build_prod_cleanup_args(session_id: str, ssh_host: str = PROD_SSH_HOST) -> list[str]:
    remote_py = (
        f'import sqlite3, sys; sid = sys.argv[1]; c = sqlite3.connect("{PROD_PB_DB}"); '
        'c.execute("DELETE FROM route_analytics_events WHERE client_session_id=?", (sid,)); '
        'c.execute("DELETE FROM place_search_events WHERE client_session_id=?", (sid,)); '
        'c.commit(); print("deleted:", c.total_changes)'
    )
    remote_cmd = f"sudo -n python3 -c {shlex.quote(remote_py)} {shlex.quote(session_id)}"
    return [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=8",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        f"HostKeyAlias={PROD_SSH_ALIAS}",
        ssh_host,
        remote_cmd,
    ]


def cleanup_prod_analytics(session_id: str, ssh_host: str = PROD_SSH_HOST) -> tuple[bool, str]:
    """Delete synthetic load-test analytics rows for `session_id` on lockdev-apps."""
    cmd = build_prod_cleanup_args(session_id, ssh_host=ssh_host)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20, check=False)
        out = (proc.stdout or proc.stderr or "").strip()
        return proc.returncode == 0, out
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def print_cleanup_hint(session_id: str) -> None:
    print("\nSynthetic analytics cleanup (optional, on lockdev-apps VM 110):")
    print("  All requests were tagged with X-Client-Session-Id=" + session_id)
    print(
        f"  ssh -o BatchMode=yes -o HostKeyAlias={PROD_SSH_ALIAS} {PROD_SSH_HOST} "
        "\"sudo -n python3 -c 'import sqlite3; "
        f"c=sqlite3.connect(\\\"{PROD_PB_DB}\\\"); "
        f"c.execute(\\\"DELETE FROM route_analytics_events WHERE client_session_id=?\\\", (\\\"{session_id}\\\",)); "
        f"c.execute(\\\"DELETE FROM place_search_events WHERE client_session_id=?\\\", (\\\"{session_id}\\\",)); "
        "c.commit(); print(\\\"deleted:\\\", c.total_changes)'\""
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="On-demand stepped load tester for Colorado Bike Map (defaults to production).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--target",
        choices=sorted(TARGET_URLS.keys()),
        default="prod",
        help="Named target environment (overridden by --base-url).",
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help="Explicit base URL (e.g. https://bike.lockdev.com or http://localhost:8081).",
    )
    parser.add_argument(
        "--connect-to",
        default=None,
        help=(
            "Override TCP destination IP/host while preserving Host header and TLS SNI "
            "(e.g. 192.168.1.46 or 100.97.153.78 to hit VM 110 directly and bypass Cloudflare/VPS rate limits)."
        ),
    )
    parser.add_argument(
        "--cleanup-prod",
        action="store_true",
        help="Automatically delete this run's synthetic analytics rows from lockdev-apps PocketBase after finishing.",
    )
    parser.add_argument(
        "--profile",
        choices=["route", "route-short", "route-long", "mixed"],
        default="route",
        help="Request workload profile.",
    )
    parser.add_argument(
        "--steps",
        default="1,2,4,8,12,16",
        help="Comma-separated concurrency levels to ramp through.",
    )
    parser.add_argument(
        "--duration",
        type=float,
        default=15.0,
        help="Duration in seconds for each concurrency step (ignored if --requests-per-step is set).",
    )
    parser.add_argument(
        "--requests-per-step",
        type=int,
        default=None,
        help="Fixed request count per step instead of time-based --duration.",
    )
    parser.add_argument(
        "--cooldown",
        type=float,
        default=2.0,
        help="Pause in seconds between concurrency steps.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="Per-request socket timeout in seconds.",
    )
    parser.add_argument(
        "--max-error-rate",
        type=float,
        default=0.05,
        help="Circuit breaker: abort further steps if error rate exceeds this fraction (0.05 = 5%%).",
    )
    parser.add_argument(
        "--max-p95-ms",
        type=float,
        default=15000.0,
        help="Circuit breaker: abort further steps if p95 latency exceeds this threshold (ms). Set 0 to disable.",
    )
    parser.add_argument(
        "--no-abort",
        action="store_true",
        help="Disable the automatic safety circuit breaker and run all steps regardless of errors/latency.",
    )
    parser.add_argument(
        "--no-keepalive",
        action="store_true",
        help="Open a fresh TCP/TLS connection per request instead of HTTP keep-alive.",
    )
    parser.add_argument(
        "--insecure",
        action="store_true",
        help="Skip TLS certificate verification.",
    )
    parser.add_argument(
        "--session-id",
        default=None,
        help="Custom X-Client-Session-Id tag (defaults to loadtest-YYYYMMDD-HHMMSS-<hex>).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=42,
        help="RNG seed for deterministic route/query selection.",
    )
    parser.add_argument(
        "--json-out",
        default=None,
        help="Optional path to write full JSON summary report.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    base_url = (args.base_url or TARGET_URLS[args.target]).rstrip("/")
    connect_to = args.connect_to
    if connect_to is None and args.base_url is None:
        connect_to = TARGET_CONNECT_TO.get(args.target)
    try:
        steps = parse_steps(args.steps)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    session_id = args.session_id or f"loadtest-{now_utc.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    duration = None if args.requests_per_step is not None else args.duration

    print(f"Colorado Bike Map Load Test")
    print(f"  Target:      {base_url}" + (f" (direct -> {connect_to})" if connect_to else ""))
    print(f"  Profile:     {args.profile}")
    print(f"  Steps:       {steps}")
    if args.requests_per_step is not None:
        print(f"  Mode:        {args.requests_per_step} requests/step")
    else:
        print(f"  Mode:        {duration:.1f}s/step (cooldown {args.cooldown:.1f}s)")
    print(f"  Keep-alive:  {not args.no_keepalive} | timeout={args.timeout:.1f}s")
    print(f"  Session tag: {session_id}")
    if args.no_abort:
        print("  Guardrails:  DISABLED (--no-abort)")
    else:
        print(f"  Guardrails:  abort if error_rate > {args.max_error_rate * 100:.1f}% or p95 > {args.max_p95_ms:.0f}ms")

    print("\nPre-flight /api/health check...")
    healthy, health_info = preflight_health(
        base_url,
        timeout=min(args.timeout, 10.0),
        insecure_tls=args.insecure,
        connect_to=connect_to,
    )
    if not healthy:
        print(f"  FAILED: {health_info}", file=sys.stderr)
        err_text = str(health_info.get("error") or "")
        if connect_to and ("Errno 65" in err_text or "No route to host" in err_text):
            print(
                "  Hint: on macOS, Homebrew/asdf Python can be blocked from LAN IPs by Local Network Privacy. "
                "Try running with `/usr/bin/python3 tools/load_test.py ...`.",
                file=sys.stderr,
            )
        return 1
    print(
        f"  OK ({health_info.get('latency_ms')} ms) | engine={health_info.get('engine')} "
        f"| nodes={health_info.get('nodes')} | edges={health_info.get('edges')} "
        f"| unified={health_info.get('unified_routing')}"
    )

    results: list[StepResult] = []
    aborted = False

    print("\nRunning stepped ramp...")
    for idx, conc in enumerate(steps):
        print(f"  -> Step {idx + 1}/{len(steps)}: concurrency={conc} ...", end="", flush=True)
        step_res = run_step(
            base_url=base_url,
            concurrency=conc,
            profile=args.profile,
            session_id=session_id,
            duration_seconds=duration,
            requests_per_step=args.requests_per_step,
            timeout=args.timeout,
            keep_alive=not args.no_keepalive,
            insecure_tls=args.insecure,
            seed=args.seed,
            connect_to=connect_to,
        )
        lat = step_res.latency_summary(ok_only=True)
        print(
            f" done ({step_res.total} reqs, {step_res.ok_rps:.2f} ok/s, "
            f"p50={lat['p50']:.0f}ms, p95={lat['p95']:.0f}ms, errs={step_res.error_count})"
        )

        if not args.no_abort:
            reason = check_circuit_breaker(step_res, args.max_error_rate, args.max_p95_ms)
            if reason:
                step_res.aborted_reason = reason
                results.append(step_res)
                aborted = True
                print(f"  !! Circuit breaker tripped at concurrency={conc}: {reason}")
                break

        results.append(step_res)
        if idx < len(steps) - 1 and args.cooldown > 0:
            time.sleep(args.cooldown)

    print_summary_table(results)
    print_bucket_breakdown(results)

    capacity = analyze_capacity(results, args.max_error_rate)
    if capacity:
        print("\nCapacity summary:")
        print(
            f"  Peak sustained throughput: {capacity['peak_ok_rps']:.2f} ok req/s "
            f"(at concurrency={capacity['peak_ok_rps_at_concurrency']})"
        )
        print(f"  Highest clean concurrency: {capacity['highest_clean_concurrency']}")
        print(
            f"  Latency knee (>2.5x p50):  concurrency={capacity['latency_knee_concurrency']} "
            f"(baseline p50={capacity['baseline_p50_ms']:.1f}ms)"
        )
        if aborted:
            print("  Note: Ramp stopped early by circuit breaker.")

    error_samples = [s for r in results for s in r.samples if not s.ok]
    if error_samples:
        print(f"\nSample errors (showing up to 5 of {len(error_samples)}):")
        for s in error_samples[:5]:
            print(f"  [{s.status}] {s.method} {s.path} ({s.latency_ms:.0f}ms): {s.error_detail}")

    if not is_local_url(base_url):
        if args.cleanup_prod:
            print(f"\nCleaning up synthetic analytics rows for {session_id} on {PROD_SSH_HOST}...")
            ok_clean, msg = cleanup_prod_analytics(session_id)
            if ok_clean:
                print(f"  OK ({msg})")
            else:
                print(f"  Cleanup failed: {msg}", file=sys.stderr)
                print_cleanup_hint(session_id)
        else:
            print_cleanup_hint(session_id)

    if args.json_out:
        report = {
            "generated_at": now_utc.isoformat(),
            "base_url": base_url,
            "connect_to": connect_to,
            "profile": args.profile,
            "session_id": session_id,
            "keep_alive": not args.no_keepalive,
            "timeout_seconds": args.timeout,
            "health": health_info,
            "capacity": capacity,
            "aborted": aborted,
            "steps": [r.to_dict() for r in results],
        }
        with open(args.json_out, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2)
        print(f"\nWrote JSON report to {args.json_out}")

    return 0 if not aborted else 1


if __name__ == "__main__":
    raise SystemExit(main())
