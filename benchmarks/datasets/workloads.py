"""Deterministic, realistic benchmark corpus for Context Origami empirical studies.

Contains:
1. `build_100_turn_workloads()`: 4 multi-turn agent sessions (25 turns each = 100 turns)
   covering Production Log Triage, Multi-File Code Engineering, Technical RFC Synthesis,
   and Bursty Hot-Cache Interactive Coding.
2. `build_live_llm_eval_tasks()`: 8 multi-turn reasoning & forensic tasks with deterministic
   ground-truth rubrics where critical evidence resides in middle/deep lines or across
   superseded draft revisions and dead-end branches.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any


def make_microservice_log(
    total_lines: int = 340,
    error_line: int = 194,
    error_code: str = "PG_DEADLOCK_40P01",
    tx_id: str = "tx_88419c",
    lock_wait_ms: int = 4750,
    secondary_warn_line: int = 268,
    pool_saturation_pct: int = 96,
) -> str:
    lines: list[str] = []
    endpoints = ["/v1/orders/checkout", "/v1/inventory/reserve", "/v1/payments/authorize", "/healthz"]
    for i in range(1, total_lines + 1):
        sec = i % 60
        minute = (i // 60) % 60
        ts = f"2026-12-18T02:{minute:02d}:{sec:02d}.{(i * 37) % 1000:03d}Z"
        if i == error_line:
            lines.append(
                f"{ts} ERROR [ledger-worker-03] DatabaseError code={error_code} "
                f"tx={tx_id} lock_wait_ms={lock_wait_ms} table=settlement_batches "
                f"detail='Process 4182 waits for ShareLock on transaction 992014; blocked by 4179'"
            )
        elif i == error_line + 1:
            lines.append(
                f"{ts} ERROR [ledger-worker-03] Traceback (most recent call last): "
                f"File 'settlement/batch_Flusher.py', line 142, in commit_batch -> raise BatchCommitAbort('{error_code}')"
            )
        elif i == secondary_warn_line:
            lines.append(
                f"{ts} WARN  [pg-pool-monitor] connection_pool_saturation={pool_saturation_pct}% "
                f"active_conns=48 max_conns=50 queue_depth=31"
            )
        elif i == total_lines:
            lines.append(f"{ts} INFO  [supervisor] worker_cycle_complete status=DEGRADED failed_batches=1")
        else:
            ep = endpoints[i % len(endpoints)]
            lat = 11 + ((i * 19) % 47)
            lines.append(
                f"{ts} INFO  [http-ingress-{(i % 4) + 1}] method=POST path={ep} "
                f"status=200 duration_ms={lat} req_id=req_{100000 + i}"
            )
    return "\n".join(lines)


def make_python_billing_module() -> str:
    """255-line realistic Python billing module with a subtle bug in `compute_tiered_rebate`."""
    header = [
        '"""Enterprise usage billing & tiered rebate engine."""',
        "",
        "from __future__ import annotations",
        "import math",
        "from dataclasses import dataclass",
        "",
        "DEFAULT_TAX_BPS = 825  # 8.25% in basis points",
        "MAX_REBATE_CAP_CENTS = 250_000",
        "ENTERPRISE_FLOOR_UNITS = 10_000",
        "",
        "@dataclass",
        "class InvoiceLine:",
        "    sku: str",
        "    units: int",
        "    unit_price_cents: int",
        "    tax_exempt: bool = False",
        "",
    ]
    helpers: list[str] = []
    # Add realistic helper functions so the target function sits around lines 155-195
    for idx in range(1, 9):
        helpers.extend(
            [
                f"def validate_ledger_partition_{idx}(account_id: str, region_code: str, strict: bool = True) -> dict:",
                f'    """Validate regional tax & currency partition ruleset #{idx}."""',
                f"    normalized = account_id.strip().upper()",
                f"    if not normalized.startswith('ACCT-'):",
                f"        raise ValueError(f'Invalid account prefix in partition {idx}: {{normalized}}')",
                f"    region = region_code.lower().strip() or 'us-east'",
                f"    checksum = sum(ord(ch) * {idx + 2} for ch in normalized) % 997",
                f"    if strict and checksum < 0:",
                f"        return {{'valid': False, 'partition': {idx}, 'region': region}}",
                f"    return {{",
                f"        'valid': True,",
                f"        'partition': {idx},",
                f"        'region': region,",
                f"        'routing_slot': checksum % 16,",
                f"    }}",
                "",
            ]
        )

    core = [
        "def compute_tiered_rebate(total_units: int, gross_subtotal_cents: int, loyalty_years: int) -> int:",
        '    """Compute volume rebate in cents for enterprise invoices."""',
        "    if total_units < ENTERPRISE_FLOOR_UNITS or gross_subtotal_cents <= 0:",
        "        return 0",
        "    if total_units >= 50_000:",
        "        base_rate_bps = 1250  # 12.50%",
        "    elif total_units >= 25_000:",
        "        base_rate_bps = 750   # 7.50%",
        "    else:",
        "        base_rate_bps = 400   # 4.00%",
        "",
        "    loyalty_bonus_bps = min(loyalty_years, 5) * 60  # +0.60% per year up to 5 years",
        "    effective_bps = base_rate_bps + loyalty_bonus_bps",
        "    # BUG: divides by 1000 instead of 10_000 for basis points (10x over-rebate before cap!)",
        "    raw_rebate_cents = (gross_subtotal_cents * effective_bps) // 1000",
        "    return min(raw_rebate_cents, MAX_REBATE_CAP_CENTS)",
        "",
        "def finalize_invoice(lines: list[InvoiceLine], loyalty_years: int = 0) -> dict:",
        '    """Aggregate lines, apply tiered rebate, and compute tax in integer cents."""',
        "    gross = sum(item.units * item.unit_price_cents for item in lines)",
        "    taxable_gross = sum(item.units * item.unit_price_cents for item in lines if not item.tax_exempt)",
        "    total_units = sum(item.units for item in lines)",
        "    rebate = compute_tiered_rebate(total_units, gross, loyalty_years)",
        "    net_before_tax = max(0, gross - rebate)",
        "    tax_ratio = (taxable_gross / gross) if gross > 0 else 0.0",
        "    tax_cents = int(round(net_before_tax * tax_ratio * (DEFAULT_TAX_BPS / 10_000.0)))",
        "    return {",
        "        'total_units': total_units,",
        "        'gross_cents': gross,",
        "        'rebate_cents': rebate,",
        "        'net_before_tax_cents': net_before_tax,",
        "        'tax_cents': tax_cents,",
        "        'grand_total_cents': net_before_tax + tax_cents,",
        "    }",
    ]
    tail: list[str] = [""]
    for idx in range(1, 5):
        tail.extend(
            [
                f"def format_audit_digest_{idx}(invoice_summary: dict) -> str:",
                f'    """Render compliance line #{idx} for downstream ERP ingestion."""',
                f"    g = invoice_summary.get('grand_total_cents', 0)",
                f"    r = invoice_summary.get('rebate_cents', 0)",
                f"    return f'ERP-DIGEST-{idx}|total={{g}}|rebate={{r}}'",
                "",
            ]
        )
    return "\n".join(header + helpers + core + tail)


def make_json_cluster_manifest(anomalous_service_idx: int = 31) -> str:
    """~310-line nested JSON service mesh configuration with one anomalous service."""
    services: dict[str, Any] = {}
    for i in range(1, 46):
        name = f"svc_mesh_node_{i:02d}"
        if i == anomalous_service_idx:
            services[name] = {
                "port": 9000 + i,
                "replicas": 1,
                "circuit_breaker": {"max_retries": 19, "timeout_ms": 42000, "fail_open": True},
                "tls_policy": "PLAINTEXT_LEGACY_OVERRIDE",
                "quota_rps": 95000,
            }
        else:
            services[name] = {
                "port": 9000 + i,
                "replicas": 3,
                "circuit_breaker": {"max_retries": 3, "timeout_ms": 1500, "fail_open": False},
                "tls_policy": "MTLS_STRICT_TLS13",
                "quota_rps": 2500,
            }
    manifest = {
        "cluster_id": "prod-ap-southeast-1",
        "schema_version": "2026.11",
        "routing_epoch": 88412,
        "services": services,
    }
    return json.dumps(manifest, indent=2)


def make_rfc_spec_document() -> str:
    """~260-line multi-section technical RFC with exact SLA & cryptographic parameters in Section 6."""
    sections: list[str] = [
        "# RFC-409: Zero-Downtime Key Rotation & Token Escrow Protocol",
        "",
        "## 1. Executive Context",
    ]
    for p in range(1, 22):
        sections.append(
            f"Paragraph 1.{p}: Regional gateway clusters process stateless bearer assertions across "
            f"multi-tenant workloads with strict isolation boundaries and deterministic replay protection."
        )
    sections.extend(["", "## 2. Threat Model & Trust Boundaries"])
    for p in range(1, 28):
        sections.append(
            f"Paragraph 2.{p}: Compromised edge caches must never recover upstream signing seeds or "
            f"extend token validity beyond the epoch grace envelope."
        )
    sections.extend(["", "## 3. Wire Framing Specification"])
    for p in range(1, 28):
        sections.append(
            f"Paragraph 3.{p}: Header frames carry a 12-byte nonce, 4-byte key-epoch identifier, "
            f"and detached Ed25519 signature serialized in canonical CBOR."
        )
    sections.extend(["", "## 4. Replication State Machine"])
    for p in range(1, 28):
        sections.append(
            f"Paragraph 4.{p}: Followers poll the quorum coordinator using monotonic version vectors "
            f"with jittered exponential backoff capped at 3,200 milliseconds."
        )
    sections.extend(["", "## 5. Telemetry & Audit Sinks"])
    for p in range(1, 28):
        sections.append(
            f"Paragraph 5.{p}: Every key transition emits an immutable append-only transparency record "
            f"hashed with BLAKE3-256 into the regional compliance ledger."
        )
    sections.extend(
        [
            "",
            "## 6. Quorum Rotation Thresholds & Grace Windows",
            "6.1 Dual-signing overlap window: exactly 420 seconds (7 minutes) during epoch cutover.",
            "6.2 Emergency revocation propagation ceiling: 1,850 milliseconds across 99.95% of edge PoPs.",
            "6.3 Escrow split-key quorum requirement: k-of-n threshold of 4-of-7 hardware security modules (HSM_FIPS_140_3_L4).",
            "6.4 Maximum clock-drift tolerance before hard rejection: +/- 2,750 milliseconds.",
            "",
            "## 7. Rollback & Disaster Recovery",
        ]
    )
    for p in range(1, 28):
        sections.append(
            f"Paragraph 7.{p}: Operators executing cold standby promotion must present two independent "
            f"offline quorum signatures signed within the preceding 900-second maintenance window."
        )
    return "\n".join(sections)


def make_draft_revision(version: int) -> str:
    """Generate version `v1..v5` of a 95-line deployment runbook where thresholds evolve."""
    canary_pct = {1: 5, 2: 10, 3: 15, 4: 8, 5: 12}[version]
    rollback_err_bps = {1: 200, 2: 150, 3: 100, 4: 75, 5: 45}[version]
    bake_minutes = {1: 15, 2: 20, 3: 30, 4: 45, 5: 35}[version]
    lines = [
        f"# Production Cutover Runbook (Revision v{version})",
        "",
        "## Rollout Parameters",
        f"- Initial canary traffic allocation: {canary_pct}%",
        f"- Automatic rollback error budget threshold: {rollback_err_bps} bps ({rollback_err_bps / 100:.2f}%)",
        f"- Mandatory stage bake duration: {bake_minutes} minutes",
        "",
        "## Standard Pre-Flight Checklist",
    ]
    for i in range(1, 78):
        lines.append(
            f"{i}. Verify shard-{i:02d} replication lag < 120ms, schema checksum locked, "
            f"and synthetic canary probe green across primary and failover zones."
        )
    return "\n".join(lines)


@dataclass
class SimTurn:
    turn_index: int
    delta_seconds: float          # Elapsed time since previous turn (tests 5m=300s cache TTL!)
    kind: str                     # "ingest_payload" | "unfold_query" | "draft_revision" | "dead_branch_attempt" | "dead_branch_resolve" | "qa_turn"
    user_prompt: str
    payload: str = ""
    payload_label: str = ""
    unfold_range: tuple[int, int] | None = None
    assistant_reply: str = ""
    evidence_line: int | None = None  # Line in `payload` required for 100% factual accuracy


def build_100_turn_workloads() -> dict[str, list[SimTurn]]:
    """Build 4 deterministic 25-turn multi-turn workloads (100 turns total)."""
    log_a = make_microservice_log(340, 194, "PG_DEADLOCK_40P01", "tx_88419c", 4750, 268, 96)
    log_b = make_microservice_log(310, 212, "REDIS_CLUSTER_MOVED_9102", "tx_55102f", 3120, 275, 89)
    code_mod = make_python_billing_module()
    json_mesh = make_json_cluster_manifest(31)
    rfc_doc = make_rfc_spec_document()

    workloads: dict[str, list[SimTurn]] = {}

    # -------------------------------------------------------------------------
    # Workload 1: Production Incident & Log Triage (25 turns, 2 pauses > 300s)
    # -------------------------------------------------------------------------
    w1: list[SimTurn] = [
        SimTurn(1, 0, "ingest_payload", "Inspect worker log #1 and summarize health.", log_a, "worker_01.log", None, "Found PG_DEADLOCK_40P01 at L194 and 96% pool saturation at L268.", 194),
        SimTurn(2, 45, "unfold_query", "Zoom into the deadlock lines around L192-L198.", "", "worker_01.log", (190, 200), "Confirmed ShareLock deadlock on settlement_batches in batch_Flusher.py:142.", None),
        SimTurn(3, 50, "ingest_payload", "Check cluster service mesh JSON config.", json_mesh, "mesh_config.json", None, "Indexed 45 mesh services.", 215),
        SimTurn(4, 40, "unfold_query", "Inspect svc_mesh_node_31 config around L210-L225.", "", "mesh_config.json", (205, 230), "svc_mesh_node_31 has PLAINTEXT_LEGACY_OVERRIDE and fail_open=True.", None),
        SimTurn(5, 65, "dead_branch_attempt", "Could DNS resolver jitter cause the batch deadlock?", "Tested coredns latency across 400 samples: p99=1.8ms, zero NXDOMAIN, zero packet loss. " * 12, "branch:incident-root", None, "DNS hypothesis ruled out.", None),
        SimTurn(6, 55, "dead_branch_attempt", "Test if TLS handshake stalls block DB pool checkout.", "Inspected Envoy TLS termination metrics: handshake p99=3.4ms, zero handshake timeouts across all pods. " * 12, "branch:incident-root", None, "TLS hypothesis ruled out.", None),
        SimTurn(7, 70, "dead_branch_attempt", "Check if Kafka consumer rebalance duplicates batch IDs.", "Audited consumer offsets for partition 0..15: zero rebalances in past 6 hours, strictly monotonic offsets. " * 12, "branch:incident-root", None, "Kafka rebalance ruled out.", None),
        SimTurn(8, 45, "dead_branch_resolve", "Record verified root cause.", "Unordered row locking in batch_Flusher.py causes lock-order inversion under >90% pool saturation.", "branch:incident-root", None, "Root cause locked in: unordered row locking + pool saturation.", None),
        SimTurn(9, 420, "ingest_payload", "After 7m pause: inspect billing module for transaction scope.", code_mod, "billing.py", None, "Mapped billing.py symbols and constants.", 172),
        SimTurn(10, 50, "unfold_query", "Check compute_tiered_rebate implementation lines.", "", "billing.py", (155, 198), "Found basis-points division bug (// 1000 instead of // 10_000).", None),
        SimTurn(11, 60, "draft_revision", "Draft incident remediation runbook v1.", make_draft_revision(1), "remediation-plan", None, "Created runbook v1 (5% canary).", None),
        SimTurn(12, 55, "draft_revision", "Update remediation runbook to v2.", make_draft_revision(2), "remediation-plan", None, "Updated runbook to v2 (10% canary).", None),
        SimTurn(13, 50, "ingest_payload", "Check secondary shard log #2.", log_b, "worker_02.log", None, "Detected REDIS_CLUSTER_MOVED_9102 at L212.", 212),
        SimTurn(14, 40, "unfold_query", "Unfold L208-L218 of worker_02.log.", "", "worker_02.log", (208, 218), "Confirmed Redis slot migration transient error on tx_55102f.", None),
        SimTurn(15, 75, "qa_turn", "Compare lock wait times between worker 1 and worker 2.", "", "", None, "Worker 1 waited 4,750ms (PG deadlock) vs Worker 2 3,120ms (Redis slot move).", None),
        SimTurn(16, 65, "draft_revision", "Refine remediation runbook to v3.", make_draft_revision(3), "remediation-plan", None, "Updated runbook to v3 (15% canary, 30m bake).", None),
        SimTurn(17, 60, "qa_turn", "Verify SQL fix ordering by primary key ASC before FOR UPDATE.", "", "", None, "Sorting settlement IDs ascending eliminates cyclic ShareLock waits.", None),
        SimTurn(18, 480, "ingest_payload", "After 8m pause: cross-check RFC-409 grace window.", rfc_doc, "rfc_409.md", None, "Indexed RFC-409 sections 1..7.", 153),
        SimTurn(19, 45, "unfold_query", "Unfold Section 6 of RFC-409.", "", "rfc_409.md", (148, 160), "Dual-signing overlap is 420s; clock-drift tolerance +/- 2,750ms.", None),
        SimTurn(20, 50, "draft_revision", "Adjust runbook to v4 respecting RFC-409.", make_draft_revision(4), "remediation-plan", None, "Updated runbook to v4 (8% canary, 75 bps rollback).", None),
        SimTurn(21, 55, "dead_branch_attempt", "Test aggressive pg_bouncer statement_timeout=250ms.", "Simulating 250ms timeout killed legitimate monthly rollup queries (p95=610ms). Rejected. " * 11, "branch:timeout-tuning", None, "250ms timeout rejected.", None),
        SimTurn(22, 45, "dead_branch_resolve", "Finalize safe lock_timeout=1800ms.", "Set lock_timeout=1800ms while keeping statement_timeout=5000ms so rollups succeed.", "branch:timeout-tuning", None, "Resolved timeout settings.", None),
        SimTurn(23, 50, "draft_revision", "Finalize runbook v5 for sign-off.", make_draft_revision(5), "remediation-plan", None, "Finalized runbook v5 (12% canary, 45 bps threshold, 35m bake).", None),
        SimTurn(24, 40, "qa_turn", "Summarize final patch + v5 rollout gates.", "", "", None, "Patch sorts batch rows + fixes //10_000 bps; rollout uses 12% canary & 45 bps gate.", None),
        SimTurn(25, 35, "qa_turn", "Produce final post-mortem sign-off checklist.", "", "", None, "Post-mortem checklist complete with all root-cause citations.", None),
    ]
    workloads["incident_triage"] = w1

    # -------------------------------------------------------------------------
    # Workload 2: Multi-File Feature Engineering & Iterative Refactoring (25 turns)
    # -------------------------------------------------------------------------
    w2: list[SimTurn] = []
    for t in range(1, 26):
        dt = 390.0 if t in (10, 19) else 52.0
        if t in (1, 4, 10, 16):
            payload = code_mod if t != 4 else json_mesh
            lbl = f"module_{t}.py" if t != 4 else "service_registry.json"
            ev = 172 if t != 4 else 215
            w2.append(SimTurn(t, 0 if t == 1 else dt, "ingest_payload", f"Read source artifact #{t}.", payload, lbl, None, f"Indexed structural symbols of {lbl}.", ev))
        elif t in (2, 5, 11, 17):
            rng = (155, 198) if t != 5 else (205, 230)
            lbl = f"module_{t - 1}.py" if t != 5 else "service_registry.json"
            w2.append(SimTurn(t, dt, "unfold_query", f"Unfold implementation lines in {lbl}.", "", lbl, rng, "Inspected exact target lines.", None))
        elif t in (6, 7, 13):
            w2.append(SimTurn(t, dt, "dead_branch_attempt", f"Try experimental refactor approach #{t}.", ("Benchmark failed latency SLA under burst load: p99 jumped from 14ms to 89ms due to lock contention. " * 12), "branch:perf-refactor", None, "Approach failed SLA.", None))
        elif t in (8, 14):
            w2.append(SimTurn(t, dt, "dead_branch_resolve", "Lock in lock-free ring-buffer design.", "Lock-free batching achieved p99=9.2ms with zero allocation spikes.", "branch:perf-refactor", None, "Verified lock-free design.", None))
        elif t in (3, 9, 15, 20, 23):
            ver = {3: 1, 9: 2, 15: 3, 20: 4, 23: 5}[t]
            w2.append(SimTurn(t, dt, "draft_revision", f"Update implementation spec to v{ver}.", make_draft_revision(ver), "feature-spec", None, f"Saved spec v{ver}.", None))
        else:
            w2.append(SimTurn(t, dt, "qa_turn", f"Verify invariant & edge cases at step {t}.", "", "", None, "All unit invariants and boundary conditions verified.", None))
    workloads["feature_engineering"] = w2

    # -------------------------------------------------------------------------
    # Workload 3: Long Technical Spec & Regulatory Synthesis (25 turns)
    # -------------------------------------------------------------------------
    w3: list[SimTurn] = []
    for t in range(1, 26):
        dt = 450.0 if t in (8, 17) else 60.0
        if t in (1, 5, 8, 14):
            w3.append(SimTurn(t, 0 if t == 1 else dt, "ingest_payload", f"Ingest compliance specification doc #{t}.", rfc_doc, f"spec_doc_{t}.md", None, f"Mapped sections 1..7 of spec_doc_{t}.md.", 153))
        elif t in (2, 6, 9, 15):
            w3.append(SimTurn(t, dt, "unfold_query", f"Unfold Section 6 quorum & SLA clauses.", "", f"spec_doc_{t - 1}.md", (147, 162), "Extracted exact 420s overlap, 4-of-7 HSM quorum, 1,850ms ceiling.", None))
        elif t in (3, 10, 12, 18, 22):
            ver = {3: 1, 10: 2, 12: 3, 18: 4, 22: 5}[t]
            w3.append(SimTurn(t, dt, "draft_revision", f"Revise compliance audit deliverable v{ver}.", make_draft_revision(ver), "audit-report", None, f"Updated deliverable to v{ver}.", None))
        elif t in (11, 19):
            w3.append(SimTurn(t, dt, "dead_branch_attempt", "Check deprecated FIPS-140-2 exemption path.", ("Legal review confirmed FIPS-140-2 sunset clause took effect Q3; exemption path invalid across all EU/APAC tenants. " * 11), "branch:regulatory-interpret", None, "Exemption path invalid.", None))
        elif t in (13, 20):
            w3.append(SimTurn(t, dt, "dead_branch_resolve", "Confirm mandatory FIPS-140-3 L4 4-of-7 quorum.", "Mandatory HSM_FIPS_140_3_L4 4-of-7 split-key quorum applies universally.", "branch:regulatory-interpret", None, "Confirmed mandatory quorum.", None))
        else:
            w3.append(SimTurn(t, dt, "qa_turn", f"Cross-verify clause consistency #{t}.", "", "", None, "Cross-reference consistent with Section 6 thresholds.", None))
    workloads["spec_synthesis"] = w3

    # -------------------------------------------------------------------------
    # Workload 4: Bursty Hot-Cache Interactive Session (Adversarial Cache Test!)
    # 24 rapid turns (<60s apart = HOT cache!) + only ONE >5m pause at Turn 16.
    # -------------------------------------------------------------------------
    w4: list[SimTurn] = []
    for t in range(1, 26):
        dt = 360.0 if t == 16 else 38.0
        if t in (1, 6, 16):
            pl = log_a if t == 1 else (code_mod if t == 6 else json_mesh)
            lb = "test_run.log" if t == 1 else ("engine.py" if t == 6 else "routes.json")
            ev = 194 if t == 1 else (172 if t == 6 else 215)
            w4.append(SimTurn(t, 0 if t == 1 else dt, "ingest_payload", f"Inspect {lb}.", pl, lb, None, f"Folded {lb} with structural index.", ev))
        elif t in (2, 7, 17):
            lb = "test_run.log" if t == 2 else ("engine.py" if t == 7 else "routes.json")
            rg = (190, 200) if t == 2 else ((155, 198) if t == 7 else (205, 230))
            w4.append(SimTurn(t, dt, "unfold_query", f"Unfold target lines in {lb}.", "", lb, rg, "Retrieved exact lines.", None))
        elif t in (4, 9, 13, 19, 23):
            ver = {4: 1, 9: 2, 13: 3, 19: 4, 23: 5}[t]
            w4.append(SimTurn(t, dt, "draft_revision", f"Iterate patch plan v{ver}.", make_draft_revision(ver), "patch-plan", None, f"Updated board to v{ver}.", None))
        elif t in (10, 11):
            w4.append(SimTurn(t, dt, "dead_branch_attempt", f"Quick hypothesis test #{t}.", ("Profiler trace showed zero allocations in serializer hot loop; bottleneck is elsewhere. " * 11), "branch:hot-loop", None, "Not in serializer.", None))
        elif t == 12:
            w4.append(SimTurn(t, dt, "dead_branch_resolve", "Resolve hot-loop investigation.", "Bottleneck isolated to connection pool mutex contention.", "branch:hot-loop", None, "Resolved mutex contention.", None))
        else:
            w4.append(SimTurn(t, dt, "qa_turn", f"Rapid follow-up check #{t}.", "", "", None, "Verified.", None))
    workloads["bursty_hot_cache"] = w4

    return workloads
