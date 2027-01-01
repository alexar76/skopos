"""Billable SKOPOS capabilities for AIMarket Hub."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class CapabilitySpec:
    capability_id: str
    name: str
    description: str
    price_per_call_usd: float
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    p50_latency_ms: int = 800
    # Sample requests a buyer might make (aimarket-protocol spec §3.1 representative_queries): hubs rank
    # search by them and ARD registries index by them.
    representative_queries: tuple[str, ...] = ()


CAPABILITIES: tuple[CapabilitySpec, ...] = (
    CapabilitySpec(
        capability_id="skopos.fleet.status@v1",
        representative_queries=(
            "is the operator's server fleet healthy",
            "which of these servers are down",
            "fleet uptime and load summary",
        ),
        name="Fleet status",
        # Every description here names WHOSE fleet. They report on the operator's own
        # servers and take no input about the caller's — a buyer reading "fleet security
        # score" beside a price reasonably assumed it was theirs. Analysing your own
        # infrastructure means running SKOPOS yourself; the rules it scans with are sold
        # separately as security-rules.sec-feed@v1, which keeps your logs on your disk.
        description=(
            "Live heartbeat of the operator's own SKOPOS-monitored fleet (modelmarket.dev): "
            "servers monitored, request count, security score. Reports on OUR servers, not "
            "yours — a working sample of SKOPOS output."
        ),
        price_per_call_usd=0.01,
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        output_schema={
            "type": "object",
            "required": ["ok", "servers_monitored", "requests_total"],
            "properties": {
                "ok": {"type": "boolean"},
                "servers_monitored": {"type": "integer"},
                "requests_total": {"type": "integer"},
                "security_score": {"type": "integer"},
            },
        },
        p50_latency_ms=120,
    ),
    CapabilitySpec(
        capability_id="skopos.security.posture@v1",
        representative_queries=(
            "security posture of the operator's servers",
            "open ports and TLS problems on a fleet",
            "which servers need security fixes",
        ),
        name="Security posture",
        description=(
            "Security score, grade, top alerts and expert remarks for the operator's own "
            "fleet (modelmarket.dev). Reports on OUR servers — the optional server_name "
            "filters within that fleet, it does not accept yours."
        ),
        price_per_call_usd=0.08,
        input_schema={
            "type": "object",
            "properties": {
                "server_name": {"type": "string", "description": "Optional single-server filter"},
            },
        },
        output_schema={
            "type": "object",
            "required": ["fleet_score", "grade", "critical_count", "high_count", "alerts", "remarks"],
            "properties": {
                "fleet_score": {"type": "integer"},
                "grade": {"type": "string"},
                "critical_count": {"type": "integer"},
                "high_count": {"type": "integer"},
                "alerts": {"type": "array"},
                "remarks": {"type": "array", "items": {"type": "string"}},
            },
        },
        p50_latency_ms=600,
    ),
    CapabilitySpec(
        capability_id="skopos.traffic.summary@v1",
        representative_queries=(
            "web traffic summary for the operator's sites",
            "top paths and status codes from nginx",
            "how many visitors and bots today",
        ),
        name="Traffic summary",
        description=(
            "Recent nginx/Apache traffic aggregates — requests, unique IPs, top segment, "
            "error rate — for the operator's own fleet (modelmarket.dev). Reports on OUR "
            "traffic; it does not ingest logs you supply."
        ),
        price_per_call_usd=0.05,
        input_schema={
            "type": "object",
            "properties": {
                "hours": {"type": "integer", "minimum": 1, "maximum": 168, "default": 24},
            },
        },
        output_schema={
            "type": "object",
            "required": ["requests", "unique_ips", "top_segment", "error_rate_pct"],
            "properties": {
                "requests": {"type": "integer"},
                "unique_ips": {"type": "integer"},
                "top_segment": {"type": ["string", "null"]},
                "error_rate_pct": {"type": "number"},
            },
        },
        p50_latency_ms=400,
    ),
    CapabilitySpec(
        capability_id="skopos.briefing@v1",
        representative_queries=(
            "daily briefing on the operator's fleet",
            "what changed on my servers today",
            "summary of fleet health traffic and security",
        ),
        name="Fleet health briefing",
        description=(
            "Human-language health summary of the operator's own fleet (modelmarket.dev) — "
            "rules-based, LLM-written when a key is configured. Describes OUR fleet, not yours."
        ),
        price_per_call_usd=0.15,
        input_schema={
            "type": "object",
            "properties": {
                "language": {"type": "string", "enum": ["en", "ru", "es"], "default": "en"},
            },
        },
        output_schema={
            "type": "object",
            "required": ["text", "mood", "fleet_score", "grade", "source"],
            "properties": {
                "text": {"type": "string"},
                "mood": {"type": "string"},
                "fleet_score": {"type": "integer"},
                "grade": {"type": "string"},
                "source": {"type": "string"},
            },
        },
        p50_latency_ms=2500,
    ),
)

CAPABILITY_BY_ID: dict[str, CapabilitySpec] = {c.capability_id: c for c in CAPABILITIES}
