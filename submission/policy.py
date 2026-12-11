"""Gateway reliability policy — THIS is the file you edit (Parts B and C).

The frozen gateway (vlab/gateway.py) imports this module and calls the hooks
below on every request. The starter version runs, but it is naive on purpose:
no retry, no circuit breaker, no per-tenant limit, no load shedding. Measure
it first (`make baseline`, `make chaos`), then improve one hook at a time and
measure again. Keep every change you can justify with a number.

Rules: standard library only; do not import from vlab/; keep hook signatures.
"""
from __future__ import annotations

import random
import threading
import time

# --------------------------------------------------------------------------
# Tunables. The lab reads these; justify each value in REPORT.md.
# --------------------------------------------------------------------------
CONFIG = {
    "primary_model": "main-large",
    "fallback_model": "fallback-small",  # outage resilience (B)
    "max_attempts": 4,               # total tries per model (retry transient errors)
    "request_timeout_s": 10.0,       # per provider call
    "max_inflight": 8,               # gateway concurrency cap (C2)
    "tenant_rate_per_s": 10.0,       # token-bucket refill per tenant, requests/s (C)
    "tenant_burst": 12,              # token-bucket capacity per tenant (C)
    "breaker_failure_threshold": 8,  # consecutive failures that open the breaker (B)
    "breaker_reset_s": 2.0,          # how long the breaker stays open (B)
    "backoff_base_s": 0.02,          # exponential backoff base (B)
    "backoff_cap_s": 0.5,            # max backoff per retry (keeps TTFT under SLO) (B)
    "honour_retry_after": False,     # B3: honour provider retry-after vs cap it (B)
}


# --------------------------------------------------------------------------
# B1 · Retry with backoff
# --------------------------------------------------------------------------
def backoff_delay(attempt: int, retry_after_s: float | None, rng: random.Random) -> float:
    """Seconds to wait before retry number `attempt` (1 = first retry).

    Exponential backoff with full jitter. Full jitter spreads out retry
    times so failed requests don't wake up together (thundering herd).

    `retry_after_s` is honoured only when `CONFIG["honour_retry_after"]`
    is True (the B3 experiment); in the shipped configuration the delay is
    always capped at `CONFIG["backoff_cap_s"]` (0.5 s) so a single retry
    never blows the 800 ms TTFT SLO on its own — provider-asked delays of
    >=1 s would (see REPORT.md, B3).
    """
    base = float(CONFIG.get("backoff_base_s", 0.05))
    cap = float(CONFIG.get("backoff_cap_s", 0.5))
    if CONFIG.get("honour_retry_after") and retry_after_s is not None:
        # Obey the server's hint (may exceed cap — used for the B3 experiment).
        return max(0.0, float(retry_after_s))
    exp = base * (2 ** (attempt - 1))
    return rng.uniform(0.0, min(cap, exp))


def is_retryable(status: int) -> bool:
    """Retry only transient server-side faults: 429 (rate limited, server
    says when), 502/503/504 (upstream unavailable / overloaded). Never retry
    4xx client errors (400/401/403/404): the same request will fail again,
    burning quota and amplifying load. 500 is ambiguous — treated as
    non-retryable here to avoid amplification on a deterministic bug."""
    return status in (429, 502, 503, 504)


# --------------------------------------------------------------------------
# B2 · Circuit breaker (one instance per model)
# --------------------------------------------------------------------------
class CircuitBreaker:
    """Three-state breaker: closed -> open after N consecutive failures ->
    half-open after `reset_s` (one probe) -> closed on success / open again.

    Thread-safe via a lock; at most one probe in flight while half-open."""

    def __init__(self, failure_threshold: int, reset_s: float):
        self.failure_threshold = failure_threshold
        self.reset_s = reset_s
        self.state = "closed"
        self.consecutive_failures = 0
        self.opened_at = None
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            if self.state == "closed":
                return True
            if self.state == "open":
                if now() - self.opened_at >= self.reset_s:
                    self.state = "half-open"  # admit exactly one probe
                    return True
                return False
            # half-open: the probe is in flight, block everyone else
            return False

    def record(self, success: bool) -> None:
        with self.lock:
            if success:
                self.consecutive_failures = 0
                if self.state != "closed":
                    self.state = "closed"
                    self.opened_at = None
                return
            self.consecutive_failures += 1
            if self.state == "half-open":
                # probe failed: reopen and restart the wait
                self.state = "open"
                self.opened_at = now()
            elif self.consecutive_failures >= self.failure_threshold:
                self.state = "open"
                self.opened_at = now()


# --------------------------------------------------------------------------
# C1 · Per-tenant token bucket
# --------------------------------------------------------------------------
class TokenBucket:
    """Requests-per-second limit for one tenant, thread-safe.

    Lazy refill: on every allow() we top the bucket up with
    (now - last) * rate tokens, capped at `burst`, and take one. Initial
    tokens = burst so a tenant may briefly exceed its steady rate but is
    then limited to `rate_per_s` requests/second on average."""

    def __init__(self, rate_per_s: float, burst: int):
        self.rate_per_s = rate_per_s
        self.burst = burst
        self.tokens = float(burst)
        self.last = now()
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            t = now()
            self.tokens = min(float(self.burst), self.tokens + (t - self.last) * self.rate_per_s)
            self.last = t
            if self.tokens >= 1.0:
                self.tokens -= 1.0
                return True
            return False


# --------------------------------------------------------------------------
# C2 · Admission control / load shedding
# --------------------------------------------------------------------------
def should_shed(inflight: int, recent_p95_ttft_ms: float | None) -> bool:
    """Admission control: shed only on gateway concurrency.

    `max_inflight` (8) is set just above the provider's 6 decode slots of
    the primary model, so once in-flight passes it, new arrivals would
    only lengthen a queue that is already above capacity — a fast 503
    frees the client to retry elsewhere instead of waiting behind
    requests that will miss the SLO.

    Deliberately NOT shedding on `recent_p95_ttft_ms`: that signal is
    measured across all tenants, so a single noisy tenant at 30 req/s
    would push the shared p95 past 800 ms and shed the innocent `shop`
    traffic too. Tenant fairness is enforced upstream by the per-tenant
    token bucket (C1), not by a global latency signal."""
    if inflight > int(CONFIG.get("max_inflight", 8)):
        return True
    return False


def now() -> float:
    return time.monotonic()
