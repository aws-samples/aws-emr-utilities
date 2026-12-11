#!/usr/bin/env python3
"""
EMR Serverless Recommender - Dual Mode with Local/S3 Support
Supports both local filesystem and S3 for input/output.
"""

import sys
import math
import json
import glob
from pathlib import Path
from typing import List, Dict, Tuple
import pandas as pd
import logging
import re

def _parse_size_to_bytes(val):
    """Parse size strings like '256m', '256MB', '1g', '1024' to bytes."""
    if not val or str(val) in ('', 'None'):
        return 0
    s = str(val).strip()
    m = re.match(r'^(\d+)\s*([a-zA-Z]*)$', s)
    if not m:
        return 0
    num = int(m.group(1))
    unit = m.group(2).upper()
    if unit in ('M', 'MB'):
        return num * 1024 * 1024
    elif unit in ('G', 'GB'):
        return num * 1024 * 1024 * 1024
    elif unit in ('K', 'KB'):
        return num * 1024
    return num

def _parse_size_to_mb(val):
    """Parse size string to megabytes."""
    b = _parse_size_to_bytes(val)
    return b // (1024 * 1024) if b else 0

def _parse_size_to_gb(val):
    """Parse size string to gigabytes (float)."""
    b = _parse_size_to_bytes(val)
    return b / (1024 ** 3) if b else 0.0

# Setup logging
logging.basicConfig(
    format="%(asctime)s %(levelname)-5s [%(name)s]  %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("dual-mode-recommender")

# Try to import S3 support
try:
    import boto3
    S3_AVAILABLE = True
except ImportError:
    S3_AVAILABLE = False
    log.warning("boto3 not available - S3 support disabled")


def is_s3_path(path: str) -> bool:
    """Check if path is S3."""
    return path.startswith('s3://')


def load_json_files(path: str, limit: int = 100) -> List[Dict]:
    """Load JSON files from S3 or local filesystem."""
    all_data = []
    
    if is_s3_path(path):
        if not S3_AVAILABLE:
            raise RuntimeError("boto3 required for S3 paths. Install: pip install boto3")
        
        # S3 path
        bucket, prefix = path.replace('s3://', '').split('/', 1)
        prefix = prefix.rstrip('/') + '/task_stage_summary/'
        
        s3_client = boto3.client('s3')
        log.info("Loading from S3: s3://%s/%s", bucket, prefix)
        
        paginator = s3_client.get_paginator('list_objects_v2')
        for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
            if 'Contents' not in page:
                continue
            
            for obj in page['Contents']:
                key = obj['Key']
                if not key.endswith('.json'):
                    continue
                
                try:
                    response = s3_client.get_object(Bucket=bucket, Key=key)
                    data = json.loads(response['Body'].read())
                    all_data.append(data)
                    
                    if len(all_data) >= limit:
                        break
                except Exception as e:
                    log.debug("Skipping %s: %s", key, e)
            
            if len(all_data) >= limit:
                break
    else:
        # Local filesystem
        search_path = Path(path) / 'task_stage_summary' / '*.json'
        log.info("Loading from local: %s", search_path)
        
        json_files = glob.glob(str(search_path))
        for json_file in json_files[:limit]:
            try:
                with open(json_file) as f:
                    data = json.load(f)
                    all_data.append(data)
            except Exception as e:
                log.debug("Skipping %s: %s", json_file, e)
    
    log.info("Loaded %d JSON files", len(all_data))
    return all_data


def _gb_to_gib(gb: float) -> float:
    return round(gb * 0.931323, 2)


def _calculate_shuffle_ratio(input_gb, read_gb, write_gb) -> float:
    if input_gb == 0:
        return 0.0
    return round((read_gb + write_gb) / input_gb * 100.0, 2)


def _is_ec2_source(spark_config: Dict) -> bool:
    """Detect if event log is from EMR on EC2 (vs EMR Serverless)."""
    return bool(spark_config.get('spark.emr_cluster_id', ''))


def _compute_broadcast_threshold(executor_memory_gb: int, max_executors: int) -> str:
    """Compute optimal broadcast threshold for Serverless target.
    Balances memory budget (10% of executor mem / 3 concurrent broadcasts)
    against network cost (total broadcast traffic < 50GB).
    Capped at 256MB to prevent OOM from concurrent broadcasts.
    """
    mem_cap_mb = int(executor_memory_gb * 1024 * 0.10 / 3)
    network_cap_mb = int(50 * 1024 / max(max_executors, 1))
    threshold_mb = min(mem_cap_mb, network_cap_mb, 256)
    return f"{threshold_mb}MB"


def _select_worker_type(input_gb: float, shuffle_ratio: float,
                        mem_pct: float = 60.0, spill_gb: float = 0.0,
                        cpu_pct: float = 50.0, orig_mem_mb: int = 0,
                        max_peak_mem_gb: float = 0, orig_cores: int = 0,
                        max_shuffle_write_per_task_gb: float = 0,
                        peak_mem_pct: float = 0, is_ec2: bool = False) -> Tuple[str, Dict]:
    # EMR Serverless memory ranges per vCPU size
    WORKER_RANGES = {
        "Small":  {"vcpu": 4,  "min_mem": 8,  "max_mem": 27, "mem_step": 1},
        "Medium": {"vcpu": 8,  "min_mem": 16, "max_mem": 54, "mem_step": 4},
        "Large":  {"vcpu": 16, "min_mem": 64, "max_mem": 108, "mem_step": 8},
    }

    # Worker selection for EC2→Serverless migration:
    # Balance memory fit + shuffle coordination (fewer executors = less N² overhead)
    if is_ec2:
        # Worker selection based on workload profile:
        # 8c: shuffle/spill-heavy jobs benefit from higher per-executor disk throughput (250 MiB/s)
        # 4c: input-heavy jobs benefit from more executors (more S3 read parallelism)
        orig_mem_gb = orig_mem_mb / 1024 if orig_mem_mb > 0 else 20
        mem_per_core = orig_mem_gb * mem_pct / 100 / max(orig_cores, 1)
        mem_for_medium = max(20, mem_per_core * (8 ** 0.7) * 1.3)

        if mem_for_medium > 54:
            size = "Large"
        elif max_shuffle_write_per_task_gb >= 1.0 or spill_gb > 20000:
            # High per-task shuffle write needs Medium for memory headroom
            size = "Medium"
        else:
            # Default to Small (4c) for S3 read parallelism
            # Worker bump logic later promotes to Medium when executor count > 60
            size = "Small"
    else:
        if spill_gb > 100:
            size = "Large"
        elif spill_gb > 10 or mem_pct > 90:
            size = "Medium"
        else:
            size = "Small"

    r = WORKER_RANGES[size]

    # Memory right-sizing: only for Serverless-source jobs where peak memory
    # was measured under the same hard cgroup enforcement.
    # EC2-source jobs always get max memory because:
    #   - YARN enforcement is soft (poll-based, executor leaks past container)
    #   - EC2 peak metrics undercount actual Serverless memory needs
    #   - First migration must succeed; right-size on the second run
    if is_ec2:
        mem = r["max_mem"]
    elif size == "Small":
        if max_peak_mem_gb > 0 and peak_mem_pct > 0:
            needed_mem = max_peak_mem_gb * 2.0
            needed_mem = max(needed_mem, 8)
            mem = min(r["max_mem"], max(r["min_mem"], int(needed_mem + 0.99)))
        elif mem_pct > 0 and orig_mem_mb > 0:
            used_gb = (orig_mem_mb / 1024) * (mem_pct / 100)
            needed_mem = used_gb * 2.0
            mem = min(r["max_mem"], max(r["min_mem"], int(needed_mem + 0.99)))
        else:
            mem = r["max_mem"]
    elif size == "Medium":
        if max_peak_mem_gb > 0:
            needed_mem = max_peak_mem_gb * 2.0
            mem = min(r["max_mem"], max(r["min_mem"], int(needed_mem / r["mem_step"] + 0.99) * r["mem_step"]))
        else:
            mem = r["max_mem"]
    else:
        mem = r["max_mem"]

    return size, {"vcpu": r["vcpu"], "memory": mem}


def _compute_exec_limits(input_gb: float, vcpu: int, partitions: int = 0,
                        mem_pct: float = 60.0, cpu_pct: float = 50.0,
                        idle_pct: float = 50.0, spill_gb: float = 0.0,
                        mode: str = "cost",
                        orig_executors: int = 0, orig_cores: int = 0,
                        orig_mem_mb: int = 0,
                        total_task_exec_hours: float = 0,
                        duration_hours: float = 0,
                        stages: list = None,
                        is_ec2_source: bool = False) -> Tuple[int, int]:
    # Work-based metrics
    work = total_task_exec_hours / duration_hours if duration_hours > 0 else 0
    orig_vcpu = orig_executors * orig_cores if orig_executors > 0 and orig_cores > 0 else 0
    eff = total_task_exec_hours / (orig_vcpu * duration_hours) if orig_vcpu > 0 and duration_hours > 0 else 0.5

    # Compute shuffle ratio from stages
    total_shuf_write = sum(s.get('shuffle_write_gb', 0) for s in (stages or []))
    total_input = sum(s.get('input_gb', 0) for s in (stages or []))
    shuf_ratio = total_shuf_write / max(total_input, 1) if total_input > 0 else (total_shuf_write / max(input_gb, 1))

    if is_ec2_source:
        # --- EC2 → Serverless: apply efficiency gain ---
        # Serverless executors are more efficient than EC2 executors due to:
        # 1. More memory per core → less spill, less GC
        # 2. Larger executors → less shuffle overhead
        # The efficiency gain depends on how much MORE memory/core Serverless provides.
        serverless_mem_per_core = 6.75  # all tiers: 27/4 = 54/8 = 108/16
        ec2_mem_per_core = (orig_mem_mb / 1024) / orig_cores if orig_cores > 0 and orig_mem_mb > 0 else 6.0

        # Memory efficiency: if EC2 had less mem/core, Serverless gains more (less spill)
        # If EC2 already had equal or more mem/core, gain is minimal
        mem_ratio = min(1.0, ec2_mem_per_core / serverless_mem_per_core)
        # Scaling: ranges from 0.47 (EC2 had low mem/core) to 0.80 (EC2 had high mem/core)
        base_efficiency = 0.47 + 0.33 * mem_ratio
        # Anchor on total source cores, not executor count: a 15-core EC2 executor
        # carries 15 cores of parallelism. The old per_exec_factor formula capped
        # each EC2 executor's contribution at 1.4 cores, which mapped a
        # 118×15c cluster (1770 cores) to 230 cores — an 87% capacity loss.
        base_cores = orig_vcpu * base_efficiency if orig_vcpu > 0 else max(50, int(input_gb / 10))

        # Rule 1: Shuffle boost for small clusters with very high shuffle ratio
        if orig_executors < 110 and shuf_ratio > 10:
            cores = base_cores + total_shuf_write / 30
        # Rule 2: Cap for large over-provisioned clusters
        elif orig_executors > 150 and shuf_ratio < 8 and eff < 0.40:
            mult = max(0.5, 1.8 - eff * 3)
            io_boost = input_gb / 5 if shuf_ratio < 1 else 0
            cores = work * mult + io_boost + 30
            # Sub-rule: high spill needs more parallelism for I/O throughput
            if spill_gb > 5000:
                cores = cores * 1.3
        else:
            cores = base_cores
    else:
        # --- Serverless source ---
        # Healthy source: match its proven capacity (+10% headroom).
        # orig_vcpu here is the OBSERVED DRA peak (extractor total_executors ×
        # cores), not the configured cap — so an over-provisioned source must
        # not be used as the anchor.
        # Rule 3: Cap for over-provisioned Serverless sources (uncapped-DRA
        # pattern). When the source ran mostly idle (low task efficiency AND
        # high idle share) at meaningful scale, size from measured work like
        # EC2 Rule 2 instead of reproducing the waste. Field-validated:
        # 454-exec/80%-idle source (eff 0.20) — old anchor recommended 499
        # execs/$29; work-based sizing gives ~116, matching the manually
        # right-sized 90-exec run that held runtime parity at $7.29.
        if orig_vcpu >= 200 and eff < 0.40 and idle_pct > 40:
            mult = max(1.1, 1.8 - eff * 3)          # same curve as Rule 2
            cores = min(work * mult + 30, orig_vcpu * 1.1)
        else:
            cores = max(work * 1.1, orig_vcpu * 1.1) if orig_vcpu > 0 else work * 1.1
            # No idle-trim on healthy sources (the former Rule 4). The
            # 2026-07-25 replicated-workload A/B (max 17 vs 15, same config
            # otherwise) tested exactly the trim mechanism: wall-clock
            # flat, billed vCPU-h ROSE 87.6 -> 93.6 (+6.8% cost). Under
            # DRA + per-second billing a lower cap doesn't release the
            # measured idle — idle_core_percentage is WITHIN-executor core
            # gaps (skew/contention), so the narrower fleet just holds the
            # same executors alive longer. The rule's founding evidence
            # (a 600 -> 432 vCPU win on the same workload) was confounded with an
            # 8c -> 16c worker shape change. Rule 3 above owns genuine
            # over-provisioning (eff < 0.40); re-add a trim only when the
            # extractor exposes fleet-level TASKLESS-executor time
            # (executor_timeline today records only add/remove events,
            # not per-executor busy spans).

    max_exec = max(4, int(cores / vcpu))  # EMR Serverless minimum is 4

    # Compute capacity floor: ensure enough cores to complete the source's
    # work within a target wall-clock.
    # - EC2 task-hours include spill/GC waste that Serverless eliminates via
    #   higher mem/core — discount by base_efficiency (validated: 2035 EC2
    #   task-hours → 1362 actual on Serverless ≈ 0.67×, matching the 0.666
    #   base_efficiency for that source).
    # - Divide by achievable slot packing (~0.70 observed at 72% CPU util on
    #   a healthy run): perfect packing across hundreds of sequential stages
    #   with ramp-up is not possible, so raw work/target undercounts.
    # - Cost target is 1.0x EC2 wall-clock (never slower than the source —
    #   the old 1.2x target shipped configs that regressed the migration).
    #   Performance target is 0.25x (4x faster), floored at 20 min wall-clock —
    #   below that, dynamic-allocation ramp-up and per-stage scheduling overhead
    #   dominate and extra parallelism is pure waste. Serverless N×T pricing
    #   makes wall-clock speed roughly core-hour-neutral above the floor.
    #   Replaces the blanket 1.5x multiplier for EC2 sources.
    #   (Validated: reproduces the proven 300-exec config for a 118×15c source.)
    if is_ec2_source and total_task_exec_hours > 0 and duration_hours > 0:
        PACKING_EFFICIENCY = 0.70
        if mode == "performance":
            target_hours = max(duration_hours * 0.25, min(duration_hours, 20.0 / 60.0))
        else:
            target_hours = duration_hours
        compute_cores_needed = (total_task_exec_hours * base_efficiency) / target_hours / PACKING_EFFICIENCY
        compute_exec_floor = max(4, int(compute_cores_needed / vcpu))
        max_exec = max(max_exec, compute_exec_floor)
    elif mode == "performance":
        # Non-EC2 sources: 1.5x for faster completion
        max_exec = int(max_exec * 1.5)

    # minExecutors: pre-warm 1/3 of max for fast ramp-up on short queries
    # Confirmed: minExec=3 causes 2x regression on short queries due to slow dynamic allocation ramp-up
    # Guard: EMR Serverless enforces initialExecutors >= 3 internally, so maxExecutors must be >= 3
    max_exec = max(3, max_exec)
    min_exec = min(max_exec, max(3, max_exec // 3))
    initial_exec = min(max_exec, max(3, max_exec // 4))

    return max_exec, min_exec


# Serverless storage limits:
# - AWS documents a per-job-run limit on shuffle, spill and disk caching
#   combined: 1 TB on releases/Regions with the raised limit, 200 GB on the
#   base limit. The advisor gates on 1 TB of cumulative shuffle written + disk
#   spill + disk cache written (the extractor's `disk_cache` block).
# - Field note (EC2 -> Serverless migrations): some jobs ran with more than
#   1 TB of shuffle written and failed only at 4.88 TiB written, so the 1 TB
#   gate is conservative for those jobs.
# - A single shuffle may not have more than 500K map tasks (one job with an
#   891K-map-task stage runs on serverless storage only because its account
#   profile raises this to 1M).
SS_MAX_JOB_FOOTPRINT_GB = 1024
SS_MAX_MAP_TASKS_PER_SHUFFLE = 500_000
# Other serverless storage requirements (AWS docs): release 7.12.0+, job
# timeout of 24 hours or less, batch workloads only, workers above 2 vCPUs.
# Scan and JVM settings added to every recommendation: data prefetch for file
# scans (chunk downloads in parallel, without the instance-type check) and
# transparent huge pages on executors. These properties are not described in the
# public EMR documentation, so confirm release support before relying on them.
DATA_PREFETCH_CONFS = {
    "spark.sql.dataprefetch.enabled": "true",
    "spark.sql.dataprefetch.filescan.parallelizeChunkDownloads": "true",
    "spark.sql.dataprefetch.filescan.checkInstanceType": "false",
}
EXECUTOR_JAVA_OPTION_THP = "-XX:+UseTransparentHugePages"
FETCH_BOUND_WAIT_PCT = 20  # fetch wait above this share of run time: tune fetch batching
SS_MAX_JOB_HOURS = 24
SS_MIN_WORKER_VCPU = 4  # EMR Serverless worker sizes are 1, 2, 4, 8, 16 (32 on request): "above 2"

# Always recommend this EMR release or the latest available one. 7.14+ carries
# the raised 1 TB serverless storage limit (in supporting Regions) and is above
# the 7.12.0 minimum for serverless storage.
RECOMMENDED_RELEASE_LABEL = "emr-7.14.0"
RECOMMENDED_RELEASE_NOTE = ("Use EMR release emr-7.14.0 or the latest available release. "
                            "Serverless storage needs 7.12.0+, and 7.14+ raises its per-job-run limit to 1 TB "
                            "in supporting Regions (200 GB otherwise).")


def _ss_ineligible_reasons(spark_config, duration_hours, worker_vcpu):
    """Reasons serverless storage cannot be used, beyond its size limits.

    Streaming is detected from streaming properties in the source config.
    Interactive sessions are not detectable from the event log.
    """
    reasons = []
    if duration_hours and duration_hours > SS_MAX_JOB_HOURS:
        reasons.append(f'run time {duration_hours:.1f} h exceeds the {SS_MAX_JOB_HOURS} h job timeout limit')
    cfg = spark_config or {}
    if any(str(k).startswith('spark.streaming.') or k == 'spark.sql.streaming.checkpointLocation' for k in cfg):
        reasons.append('streaming workloads are not supported (batch only)')
    if worker_vcpu is not None and worker_vcpu < SS_MIN_WORKER_VCPU:
        reasons.append(f'workers of {worker_vcpu} vCPU or fewer are not supported (needs more than 2 vCPUs)')
    return reasons


# --- Application capacity, fast start, failure exclusion, spill diagnosis ---

FAST_START_MAX_VCPU = 128  # start count capped at this many vCPU
EXCLUDE_MIN_FAILURES = 5          # failed tasks before excludeOnFailure is worth setting
EXCLUDE_HOST_SHARE = 0.5          # one host holds at least this share of the failures
SPILL_TASK_MEM_FRACTION = 0.25    # shuffle read per task above this share of task memory: partitions too big
SPILL_TASK_MEM_SHARE_OF_WORKER = 0.6  # spark.memory.fraction default


def _clamp_to_application_capacity(rec, application_max_vcpu):
    """Limit maxExecutors to the application's maximumCapacity (vCPU).

    The application budget is shared by every run on it, so a recommendation
    above it can never be reached. Returns a warning dict when it clamped.
    """
    if not application_max_vcpu:
        return None
    w = rec["worker"]
    cap = max(1, int(application_max_vcpu) // w["vcpu"])
    if w["max_executors"] <= cap:
        return None
    before = w["max_executors"]
    w["max_executors"] = cap
    w["min_executors"] = min(w["min_executors"], cap)
    w["total_vcpu_capacity"] = cap * w["vcpu"]
    w["total_memory_capacity"] = cap * w["memory_gb"]
    cfg = rec["spark_configs"]
    if "spark.dynamicAllocation.maxExecutors" in cfg:
        cfg["spark.dynamicAllocation.maxExecutors"] = str(cap)
    for k in ("spark.dynamicAllocation.minExecutors", "spark.dynamicAllocation.initialExecutors"):
        if k in cfg and int(cfg[k]) > cap:
            cfg[k] = str(cap)
    return {
        'type': 'application_max_capacity_clamp',
        'severity': 'MEDIUM',
        'message': (f'maxExecutors lowered from {before} to {cap}: the application maximumCapacity of '
                    f'{application_max_vcpu} vCPU admits {cap} workers of {w["vcpu"]} vCPU. The budget is shared '
                    'with every other run on the application, so raise maximumCapacity or accept a longer run.'),
        'recommendation': f'spark.dynamicAllocation.maxExecutors={cap}',
        'affected_stages': [],
    }


def _apply_fast_start(rec):
    """Opt-in: start with enough executors and let Spark begin before all register.

    Start count = min(maxExecutors, 128 vCPU worth of workers), set as both
    initialExecutors and minExecutors. Spark begins once a quarter have
    registered or after 10 s. maxExecutors is left as is (it is the limit
    that keeps the start from holding idle capacity).
    """
    w, cfg = rec["worker"], rec["spark_configs"]
    start = max(1, min(w["max_executors"], FAST_START_MAX_VCPU // w["vcpu"]))
    if start <= int(cfg.get("spark.dynamicAllocation.minExecutors", 0) or 0):
        start = int(cfg.get("spark.dynamicAllocation.minExecutors"))
    cfg["spark.dynamicAllocation.initialExecutors"] = str(start)
    cfg["spark.dynamicAllocation.minExecutors"] = str(start)
    w["min_executors"] = start
    cfg["spark.scheduler.minRegisteredResourcesRatio"] = "0.25"
    cfg["spark.scheduler.maxRegisteredResourcesWaitingTime"] = "10s"
    return {
        'type': 'fast_start',
        'severity': 'LOW',
        'message': (f'Fast start (opt-in): start with {start} workers ({start * w["vcpu"]} vCPU, up to '
                    f'{FAST_START_MAX_VCPU}) and begin once 25% have registered or after 10 s, so early stages do '
                    'not wait on executor ramp-up. Measured on benchmark workloads only; A/B it on this job and '
                    'keep maxExecutors as the cost limit.'),
        'recommendation': f'spark.dynamicAllocation.minExecutors={start}',
        'affected_stages': [],
    }


def _exclude_on_failure(failure_summary):
    """(config, note) when failures concentrate on a few hosts, else ({}, None)."""
    fs = failure_summary or {}
    failed = fs.get("failed_tasks", 0) or 0
    if failed < EXCLUDE_MIN_FAILURES or (fs.get("top_failure_host_share") or 0) < EXCLUDE_HOST_SHARE:
        return {}, None
    cfg = {"spark.excludeOnFailure.enabled": "true"}
    if (fs.get("fetch_failed") or 0) > 0:
        cfg["spark.excludeOnFailure.application.fetchFailure.enabled"] = "true"
    return cfg, {
        'type': 'exclude_on_failure',
        'severity': 'MEDIUM',
        'message': (f'{failed} task failures ({fs.get("fetch_failed", 0)} fetch failures, '
                    f'{fs.get("executor_lost", 0)} executor losses); one host accounts for '
                    f'{round(100 * fs["top_failure_host_share"])}% of them. Excluding failing hosts stops '
                    'retries from landing on the same bad worker.'),
        'recommendation': 'spark.excludeOnFailure.enabled=true',
        'affected_stages': [],
    }


def _spill_diagnosis(stages_raw, worker_cfg):
    """Say which kind of spill each spilling stage has, and the fix for it.

    Reduce-side (reads shuffle): bytes per task are large against the memory a
    task gets, so raise partitions. Map-side (scans input): the input split is
    large against task memory, so lower spark.sql.files.maxPartitionBytes or
    use more memory per core. Other spill with a small per-task load points at
    a wide row or join build side; raise memory per core. Heuristic, from
    stage totals: no plan is read.
    """
    task_mem_gb = worker_cfg["memory"] / max(worker_cfg["vcpu"], 1) * SPILL_TASK_MEM_SHARE_OF_WORKER
    notes = []
    for s in stages_raw or []:
        spill = max(s.get('disk_spill_gb') or 0, 0)
        tasks = s.get('num_tasks') or 0
        if spill < 1 or tasks <= 0:
            continue
        read_pt = (s.get('shuffle_read_gb') or 0) / tasks
        input_pt = (s.get('input_gb') or 0) / tasks
        sid = s.get('stage_id')
        if read_pt > SPILL_TASK_MEM_FRACTION * task_mem_gb:
            cause, fix = 'reduce_side_partition_too_large', (
                f'each task reads {read_pt * 1024:.0f} MB of shuffle against ~{task_mem_gb * 1024:.0f} MB of task '
                'memory; raise spark.sql.shuffle.partitions for this stage')
        elif input_pt > SPILL_TASK_MEM_FRACTION * task_mem_gb:
            cause, fix = 'map_side_input_split_too_large', (
                f'each task scans {input_pt * 1024:.0f} MB against ~{task_mem_gb * 1024:.0f} MB of task memory; '
                'lower spark.sql.files.maxPartitionBytes or use a worker with more memory per core')
        else:
            cause, fix = 'wide_rows_or_join_build_side', (
                'per-task input is small, so the spill comes from wide rows, a large join build side or an '
                'aggregation buffer; give tasks more memory (more memory per core) or broadcast the small join side')
        notes.append((spill, {
            'type': f'spill_{cause}', 'severity': 'MEDIUM',
            'message': f'Stage {sid} spilled {spill:.0f} GB to disk: {fix}.',
            'recommendation': fix.split(';')[-1].strip(),
            'affected_stages': [sid],
        }))
    notes.sort(key=lambda x: -x[0])
    return [n for _, n in notes[:3]]  # the three largest spillers


# --- Executor count and layout guards ---

# One executor serving more shuffle than this slows every reducer fetching from
# it: A/B runs of shuffle-heavy jobs on 16-vCPU layouts that served 29-81 GB of
# shuffle write per executor spent 1.5-2.4x more task time in fetch wait than
# 4-8 vCPU layouts serving 1-25 GB. Advice only; see _serving_load_note.
MAX_SHUFFLE_SERVED_PER_EXECUTOR_GB = 30
# vCPU above which a recommendation deserves a check of the application's
# maximumCapacity and the account quota.
CAPACITY_REVIEW_VCPU = 8000


def _peak_task_demand(stages):
    """Most tasks that can be runnable at once, from the stage DAG.

    Stages at the same depth do not depend on each other, so their tasks can run
    together; the widest depth bounds useful parallelism. Returns 0 when the
    stages are unknown. Stages with no parent information all count as depth 1,
    which only raises the bound (never undersizes).
    """
    by_id = {s.get('stage_id'): s for s in (stages or []) if s.get('stage_id') is not None}
    depth = {}

    def depth_of(sid, seen=()):
        if sid in depth:
            return depth[sid]
        parents = [p for p in (by_id[sid].get('parent_ids') or []) if p in by_id and p not in seen]
        depth[sid] = 1 + max((depth_of(p, seen + (sid,)) for p in parents), default=0)
        return depth[sid]

    per_depth = {}
    for sid, s in by_id.items():
        d = depth_of(sid)
        per_depth[d] = per_depth.get(d, 0) + int(s.get('num_tasks') or 0)
    return max(per_depth.values(), default=0)


def _bound_by_task_demand(max_exec, min_exec, vcpu, stages):
    """Lower max/min executors to what the job can keep busy.

    Cores beyond the most tasks that can run at once never do work but are still
    allocated by dynamic allocation. Never goes below the 3-executor minimum.
    """
    demand = _peak_task_demand(stages)
    if demand <= 0:
        return max_exec, min_exec, False
    needed = max(3, -(-demand // vcpu))  # ceil
    if max_exec <= needed:
        return max_exec, min_exec, False
    return needed, min(min_exec, needed), True


def _capacity_review_note(total_vcpu, worker_vcpu):
    """Warning when the recommendation could ask for more vCPU than an application usually allows."""
    if total_vcpu <= CAPACITY_REVIEW_VCPU:
        return None
    return {
        'type': 'application_capacity_review',
        'severity': 'MEDIUM',
        'message': (f'maxExecutors x {worker_vcpu} vCPU is up to {total_vcpu} vCPU. Check the application '
                    'maximumCapacity and the account vCPU quota: workers beyond either limit are not allocated, '
                    'and runs queue or slow down. Pass --application-max-vcpu to cap the recommendation.'),
        'recommendation': 'raise maximumCapacity or pass --application-max-vcpu',
        'affected_stages': [],
    }


def _serving_load_note(worker_cfg, max_exec, shuffle_write_gb, source_cores, proven_shape):
    """Warning when 16 vCPU executors would each serve a lot of shuffle.

    Advice only: validated configurations on 16 vCPU executors exist (the golden
    fixtures include several), so the layout is not changed. The warning applies
    when the source did not run 16 vCPU executors and the proven-shape rule did
    not apply, because then nothing shows the larger shape serves this shuffle.
    """
    if worker_cfg["vcpu"] != 16 or proven_shape or (source_cores or 0) >= 16:
        return None
    served = shuffle_write_gb / max(max_exec, 1)
    if served <= MAX_SHUFFLE_SERVED_PER_EXECUTOR_GB:
        return None
    return {
        'type': 'shuffle_serving_load_layout',
        'severity': 'MEDIUM',
        'message': (f'16 vCPU workers would each serve ~{served:.0f} GB of shuffle write (above '
                    f'{MAX_SHUFFLE_SERVED_PER_EXECUTOR_GB} GB), and every reducer fetches from them over the network. '
                    f'The source did not run 16 vCPU executors, so nothing shows this shape serves the shuffle well. '
                    f'If fetch wait is high, A/B 8 vCPU workers with {max_exec * 2} executors (same total cores).'),
        'recommendation': 'A/B spark.executor.cores=8',
        'affected_stages': [],
    }


# Average shuffle block size below which a reduce stage on EMR Serverless
# local disk becomes fetch-bound. Every executor serves its own shuffle (no
# external shuffle service), so per-block overhead is paid per host. Measured
# on one 11 TB reduce stage: 20 KB blocks (8000 partitions) $43.42 ->
# 79 KB (2000) $30.29 -> 157 KB (1000) $31.86 with fetch-wait unchanged past
# ~80 KB (the stage becomes per-host bandwidth-bound there).
MIN_SHUFFLE_BLOCK_KB = 80

# Map-task count of a shuffle-writing stage above which local-disk shuffle
# blocks get tiny at any spill-safe reducer count. Measured: a 230,400-task
# scan feeding three joins of one 1.92 TB shuffle ran at 2000 reducers with
# ~5 KB blocks and 94-95% fetch-wait on local disk (+69% vs EC2); on
# serverless storage the same joins went 16 -> 2.5 min (-36% vs EC2). Two more
# jobs (230K and 891K map tasks) won on serverless storage the same way.
HUGE_MAP_TASKS = 100_000


def _reduce_stage_blocks(stages):
    """Per reduce stage: bounds on the average shuffle block size, and the
    fetch-wait share of its task time.

    The true average block lies between two estimates, each wrong in one
    direction:
    - block_kb_low = bytes read / (map tasks x reduce tasks), map tasks summed
      over the parent stages that wrote shuffle. A stage that unions N
      branches pairs each reducer with one branch's maps only, so this
      undercounts by up to N^2 (an 11 TB 4-branch stage measured 19.5 KB here
      vs ~78 KB real).
    - block_kb_high = bytes read / "Blocks Fetched". AQE batch fetch merges
      contiguous blocks into one fetch, so this overcounts (one job reported
      297 MB "blocks"); it matched the real size on the union stage above.
    Needs the extractor's optional `shuffle_fetch_wait_sec` (and
    `parent_ids` / `shuffle_blocks_fetched` for the two bounds); returns []
    without it so every rule that depends on this stays dormant on old
    extractions.
    """
    by_id = {s.get('stage_id'): s for s in (stages or []) if isinstance(s, dict)}
    out = []
    for s in by_id.values():
        read_gb = s.get('shuffle_read_gb') or 0
        if read_gb <= 0 or 'shuffle_fetch_wait_sec' not in s:
            continue
        reducers = s.get('num_tasks') or 0
        maps = sum((by_id[pid].get('num_tasks') or 0) for pid in (s.get('parent_ids') or [])
                   if pid in by_id and (by_id[pid].get('shuffle_write_gb') or 0) > 0)
        blocks = s.get('shuffle_blocks_fetched') or 0
        task_sec = s.get('total_task_time_sec') or 0
        out.append({
            'stage_id': s.get('stage_id'),
            'read_gb': read_gb,
            'reducers': reducers,
            'maps': maps,
            'block_kb_low': (read_gb * 1024 * 1024 / (maps * reducers)
                             if maps > 0 and reducers > 0 else None),
            'block_kb_high': read_gb * 1024 * 1024 / blocks if blocks > 0 else None,
            'fetch_wait_sec': s.get('shuffle_fetch_wait_sec') or 0,
            'fetch_share': (s.get('shuffle_fetch_wait_sec') or 0) / task_sec if task_sec > 0 else 0.0,
        })
    return out


def _fetch_bound_partition_ceiling(stages, src_partitions):
    """Highest spark.sql.shuffle.partitions that keeps every fetch-bound reduce
    stage at >= MIN_SHUFFLE_BLOCK_KB average blocks, or None.

    With the map side fixed, a reduce stage's blocks shrink in proportion to
    its reducer count, so the source's block size scales to any partition
    count: block(p) = block(src) x src_partitions / p. Uses block_kb_high
    (the optimistic bound) so the ceiling is never tighter than the data
    supports. Only stages that are fetch-bound (>40% of task time in
    fetch-wait, >=100 GB read) AND carry >=25% of the job's fetch-wait bind
    it: stages whose blocks are tiny because of a huge map count (scans of
    50K+ files) barely move with partitions and are not where the time goes.

    Field evidence (11 TB 4-branch reduce on 8c local disk): 8000 partitions
    (20 KB blocks) $43.42 -> 2000 (79 KB) $30.29 -> 1000 (157 KB) $31.86, and
    the recommender sized 4510 from the 1000-partition run's spill - 35 KB
    blocks, the shape that ran worst.
    """
    if not src_partitions or src_partitions <= 0:
        return None
    blocks = _reduce_stage_blocks(stages)
    total_fetch_wait = sum(b['fetch_wait_sec'] for b in blocks)
    if total_fetch_wait <= 0:
        return None
    ceiling = None
    for b in blocks:
        if (b['read_gb'] < 100 or b['fetch_share'] <= 0.40 or not b['block_kb_high']
                or b['fetch_wait_sec'] < 0.25 * total_fetch_wait):
            continue
        stage_ceiling = int(src_partitions * b['block_kb_high'] / MIN_SHUFFLE_BLOCK_KB)
        ceiling = stage_ceiling if ceiling is None else min(ceiling, stage_ceiling)
    return ceiling


def _driver_only_tail(task_activity):
    """Driver-only time at the end of the app, plus the longest mid-app idle gap.

    Reads the extractor's optional `task_activity` block (TaskEnd launch/finish
    times). Returns (tail_sec, max_idle_gap_sec) or (None, None) when absent -
    older extractions have no such block, so every rule that depends on it
    stays dormant for them.

    On EMR Serverless with local shuffle disks, shuffle tracking keeps every
    executor that holds shuffle data alive through the tail (no timeout by
    default), so a long output job commit bills the whole fleet while no task
    runs. Measured: 13.7 of 30.4 min (2,000-file commit) and 5.0 of 11.9 min
    (600-file commit), ~50% of paid core-hours idle.
    """
    if not isinstance(task_activity, dict):
        return None, None
    tail = task_activity.get('driver_only_tail_sec')
    if tail is None:
        return None, None
    return max(0.0, float(tail)), float(task_activity.get('max_idle_gap_sec') or 0.0)


def _tail_shuffle_tracking_timeout(task_activity):
    """spark.dynamicAllocation.shuffleTracking.timeout (seconds) that releases
    executors during a long driver-only tail, or None.

    The timeout is 3x the longest mid-app idle gap (floor 300 s, cap 900 s),
    so executors are never released between stages that still need their
    shuffle - only in the tail. It fires only when the tail is at least twice
    the timeout. Measured: a 13.7-min commit tail with all executors held;
    timeout + min 2 executors took that job $11.26 -> $3.97 together with
    other changes.
    """
    tail, gap = _driver_only_tail(task_activity)
    if tail is None:
        return None
    timeout = int(min(900, max(300, 3 * gap)))
    return timeout if tail >= 2 * timeout else None


# shuffle_optimized disk throughput (GB/s) by worker vCPU x disk size —
# the EMR Serverless service-side tier table (verified empirically via
# per-tier disk benchmark runs on each worker shape).
# Entries: (min_disk_gib, throughput_gbps), largest tier first. KEY FACT:
# on <=8 vCPU workers every size >=170G serves the SAME 250 MiB/s — a
# bigger disk on a small worker buys capacity only, never bandwidth.
_DISK_THROUGHPUT_TIERS = {
    8:  [(170, 0.250), (0, 0.125)],
    16: [(1000, 0.500), (170, 0.250), (0, 0.125)],
    32: [(2000, 1.000), (1500, 0.750), (1000, 0.500), (170, 0.250), (0, 0.125)],
}


def _disk_tiers_for_vcpu(worker_vcpu: int) -> list:
    if worker_vcpu <= 8:
        return _DISK_THROUGHPUT_TIERS[8]
    if worker_vcpu <= 16:
        return _DISK_THROUGHPUT_TIERS[16]
    return _DISK_THROUGHPUT_TIERS[32]


def _calculate_executor_disk(shuffle_write_gb: float, disk_spill_gb: float,
                             max_executors: int, worker_vcpu: int = 4,
                             stages: list = None,
                             fetch_wait_pct: float = 0.0,
                             mode: str = "cost") -> str:
    """Attach shuffle_optimized disk sized from per-executor need and
    measured serving demand — never from fleet-total volume.

    Field validation (replicated customer ETL, 2026-07: 2.26TB fleet
    shuffle, 9.7x spill):
    this function's old fleet-total rule (>2000G shuffle -> 2000G disk)
    billed $8/run for disks whose throughput tier was IDENTICAL to 200G —
    per the control-plane table above, 8c workers cap at 250 MiB/s at any
    size. The same job then ran healthier on 500G (fetch-wait 3.1%) and,
    on 16c workers where 1000G is a real tier, fastest at 1000G. Replica
    matrix confirmed the tier boundary directly: 16c@500G ran 1.5x the
    task-hours of 16c@1000G on the same data.

    Three independent constraints, each tiered by THIS worker's table:

    1. CAPACITY — this executor's share of shuffle write + disk spill,
       x1.5 for uneven distribution. (Memory-spill bytes are the same data
       as disk-spill bytes pre-compression — counting both double-counts.)
    2. SERVING — peak sustained per-host disk IO must fit the tier's
       throughput with x1.5 headroom. Sizes from workload arithmetic, not
       from what disk the source ran with (evidence-conditioned-on-
       treatment guard). If NO tier on this worker shape can sustain the
       demand (8c fleet needing >250 MiB/s), disk cannot fix it — take the
       biggest useful tier and leave worker-shape escalation to the sizing
       matrix, which is the actual cure.
       IOPS floor: throughput tiers are flat across sizes on 8c, but IOPS
       still scale with size (~3K@200G -> ~16K@2000G), and high-fan-in
       shuffle serving is IOPS-bound. A/B 2026-07-25 (replicated customer job, 92x8c, 1.7TB
       peak-stage shuffle): 200G ran +17.5% wall vs 2000G with shuffle
       write inflated 3365->3979 GB; a prior disk sweep on the same job
       was monotonic — 500G=730s/$8.42, 1000G=531s/$6.79, 2000G=404s/$4.85
       (biggest disk fastest AND cheapest). So when serving demand exceeds
       the base tier on a flat-throughput shape, floor at 1000G, and at
       2000G once demand crosses half the shape's ceiling. Shapes with
       real throughput tiers (16c/32c) already land on large disks via
       the throughput math — their demand-sized picks won their A/Bs.
    3. EVIDENCE — observed serving harm (FetchFailed retries, or
       fetch-wait > 10%) escalates one tier boundary when a higher tier
       EXISTS for this shape. PR #191 harm-gate pattern: volume alone is
       not evidence.
    4. PERF MODE floors at the shape's MAX-throughput tier. Demand math
       sizes serving (shuffle read fan-out over hosts) but spill I/O
       scales with the CORES doing the work, not the host count — a big
       perf fleet passes the serving check while every worker still
       writes/merges its spill through the base tier. Replica matrix:
       the healthy/degraded boundary tracked per-vCPU disk bandwidth
       (~31 MiB/s/vCPU healthy, ~15.6 degraded at 1.4-1.5x task-hours),
       and each shape reaches ~31 exactly at its top tier — 8c@170G+,
       16c@1000G, 32c@2000G. Perf mode pays for wall-clock; shipping it
       on a half-bandwidth disk defeats the mode. Cost mode keeps
       demand-based sizing (spill-tolerant by definition).
    """
    landed = shuffle_write_gb + disk_spill_gb
    if landed < 20:
        return ""  # Minimal shuffle — default disk sufficient
    hosts = max(max_executors, 1)
    tiers = _disk_tiers_for_vcpu(worker_vcpu)

    # 1) capacity
    per_exec = landed / hosts
    capacity_gb = max(200, min(2000, int(per_exec * 1.5 / 20) * 20 + 20))

    # 2) serving demand: peak sustained per-host disk IO across real stages
    demand = 0.0
    for s in (stages or []):
        dur = s.get("duration_sec") or 0
        if dur <= 30:
            continue  # too short for reliable rate; can't be rate-limiting
        io_gb = ((s.get("shuffle_read_gb") or 0)
                 + (s.get("shuffle_write_gb") or 0)
                 + (s.get("disk_spill_gb") or 0))
        demand = max(demand, io_gb / dur / hosts)
    # smallest tier on THIS worker shape that sustains demand x1.5;
    # if none does, the largest tier is the best disk can do here
    tier_floor = 200
    needed = demand * 1.5
    if needed > tiers[-1][1]:  # above the base 125 MiB/s tier
        sustaining = [min_gib for min_gib, gbps in tiers if gbps >= needed]
        tier_floor = max(200, min(sustaining) if sustaining else tiers[0][0])
        # IOPS floor (see docstring): on shapes whose throughput ceiling is
        # flat across sizes, the throughput table alone says "bigger buys
        # nothing" — but serving-bound stages are IOPS-bound and IOPS scale
        # with size. Floor at 1000G; 2000G once demand crosses half the
        # shape's ceiling.
        shape_ceiling = tiers[0][1]
        flat_throughput = len({gbps for _, gbps in tiers if gbps > tiers[-1][1]}) <= 1
        if flat_throughput:
            tier_floor = max(tier_floor,
                             2000 if needed >= shape_ceiling * 0.5 else 1000)

    # 3) evidence escalation: one tier boundary up, where one exists.
    # On flat-throughput shapes the throughput table has no boundary above
    # 200G, which left FetchFailed fleets on the 3K-IOPS disk — escalate
    # up the IOPS ladder (200 -> 1000 -> 2000) instead. Evidence of harm
    # trumps demand arithmetic (PR #191 pattern), so this applies even
    # when the serving check above did not fire.
    fetch_fail = any("FetchFailed" in (s.get("failure_reason") or "")
                     for s in (stages or []))
    if fetch_fail or fetch_wait_pct > 10:
        flat = len({gbps for _, gbps in tiers if gbps > tiers[-1][1]}) <= 1
        if flat:
            tier_floor = 2000 if tier_floor >= 1000 else 1000
        else:
            boundaries = sorted(min_gib for min_gib, _ in tiers if min_gib > 0)
            higher = [b for b in boundaries if b > tier_floor]
            if higher:
                tier_floor = higher[0]

    # 4) perf mode: floor at this shape's max-throughput tier (see above)
    if mode == "performance":
        tier_floor = max(tier_floor, tiers[0][0], 200)

    return f"{max(capacity_gb, tier_floor)}G"


def _size_to_bytes(value):
    """'512m' / '1g' / '134217728' -> bytes (0 if unparseable)."""
    v = str(value).strip().lower()
    mult = {'k': 1024, 'm': 1024 ** 2, 'g': 1024 ** 3, 't': 1024 ** 4}
    try:
        return int(float(v[:-1]) * mult[v[-1]]) if v and v[-1] in mult else int(float(v.rstrip('b')))
    except ValueError:
        return 0


def _max_partition_bytes(input_gb: float, advisory_bytes: int = 0) -> str:
    """Compute maxPartitionBytes for scan stages.
    
    Controls how much data each scan task reads. Should be large enough
    to avoid excessive task overhead but small enough to fit in memory.
    For shuffle-heavy jobs, scan partition size matters less (AQE reshuffles).
    """
    if advisory_bytes >= 500_000_000:  # 500MB+ advisory — large partitions OK
        return "512m"
    elif advisory_bytes >= 256_000_000:
        return "256m"
    elif advisory_bytes > 0:
        # Align scan partitions with advisory to reduce coalescing overhead
        return "128m"
    # No advisory: scale with input size
    if input_gb >= 2000:
        return "512m"
    elif input_gb >= 500:
        return "256m"
    return "128m"


def _get_timeout_configs(input_gb: float, duration_hours: float) -> Dict[str, str]:
    import math
    if math.isnan(input_gb): input_gb = 0
    if math.isnan(duration_hours): duration_hours = 0
    base_timeout = 600
    data_factor = int(input_gb / 1000) * 60
    duration_factor = int(duration_hours) * 120 if duration_hours else 0
    shuffle_timeout = min(max(base_timeout + data_factor + duration_factor, 600), 1800)
    network_timeout = shuffle_timeout * 2
    
    return {
        "spark.network.timeout": f"{network_timeout}s",
        "spark.shuffle.io.connectionTimeout": f"{shuffle_timeout}s",
    }


def _get_s3_retry_configs(input_gb: float, output_gb: float = 0) -> Dict[str, str]:
    if input_gb < 100:
        retries = "5"
    elif input_gb < 1000:
        retries = "10"
    else:
        retries = "15"
    
    s3_io_gb = input_gb + output_gb
    if s3_io_gb > 1000:
        attempts_maximum = "15"
    elif s3_io_gb > 100:
        attempts_maximum = "10"
    else:
        attempts_maximum = None  # use Hadoop default (5)
    
    configs = {
        "spark.hadoop.fs.s3a.retry.limit": retries,
        "spark.hadoop.fs.s3a.connection.ssl.enabled": "true",
    }
    if attempts_maximum:
        configs["spark.hadoop.fs.s3a.attempts.maximum"] = attempts_maximum
    return configs


def _get_iceberg_configs() -> Dict[str, str]:
    return {
        "spark.sql.catalog.spark_catalog": "org.apache.iceberg.spark.SparkSessionCatalog",
        "spark.sql.catalog.spark_catalog.type": "hive",
        "spark.sql.extensions": "org.apache.iceberg.spark.extensions.IcebergSparkSessionExtensions",
    }



def _detect_window_group_limit_skew(stages, duration_min):
    """Detect WindowGroupLimit-induced skew: few tasks, long duration, high spill/skew."""
    findings = []
    for s in stages:
        num_tasks = s.get('num_tasks', 0)
        duration_sec = s.get('duration_sec', 0) or 0
        total_task_time = s.get('total_task_time_sec', 0) or 0
        mem_spill_gb = s.get('mem_spill_gb', 0) or 0
        if num_tasks == 0 or duration_sec == 0 or total_task_time == 0:
            continue
        avg_task_time = total_task_time / num_tasks
        skew_ratio = duration_sec / avg_task_time if avg_task_time > 0 else 0
        is_few_tasks = num_tasks < 50
        is_long = duration_sec > 1800
        is_skewed = skew_ratio > 5.0
        has_spill = mem_spill_gb > 100
        if is_few_tasks and is_long and (is_skewed or has_spill):
            pct_of_job = (duration_sec / 60) / duration_min * 100 if duration_min > 0 else 0
            findings.append({
                'stage_id': s.get('stage_id'),
                'num_tasks': num_tasks,
                'duration_min': round(duration_sec / 60, 1),
                'skew_ratio': round(skew_ratio, 1),
                'mem_spill_gb': round(mem_spill_gb, 1),
                'pct_of_job': round(pct_of_job, 1),
            })
    return findings



def _detect_window_group_limit_coalesce_regression(stages, sql_executions, executor_summary):
    """Detect WindowGroupLimit regression from AQE coalescing imbalance."""
    has_window = any('Window ' in (sq.get('physical_plan_description', '') or '') or
                     'Window[' in (sq.get('physical_plan_description', '') or '')
                     for sq in sql_executions)
    if not has_window:
        return False
    small_coalesced = [s for s in stages if 1 < s.get('num_tasks', 0) < 100]
    if len(small_coalesced) <= 10:
        return False
    fetch_failed_large = [s for s in stages
                          if s.get('failure_reason')
                          and 'FetchFailed' in (s.get('failure_reason') or '')
                          and s.get('num_tasks', 0) > 500]
    if not fetch_failed_large:
        return False
    nearby = sum(1 for sm in small_coalesced for fl in fetch_failed_large
                 if abs(sm['stage_id'] - fl['stage_id']) <= 30)
    if nearby <= 5:
        return False
    dead = executor_summary.get('dead_executors', 0)
    total = executor_summary.get('total_executors', 1)
    if total > 0 and dead / total >= 0.10:
        return False
    return True

def generate_dual_recommendations(input_path: str, limit: int = 100,
                                  target_partition_size_mib: int = 1024,
                                  serverless_storage: bool = False,
                                  application_max_vcpu: int = 0,
                                  fast_start: bool = False) -> Tuple[List[Dict], List[Dict]]:
    """Generate cost, performance, and IO-optimized recommendations."""

    # Load metrics
    all_data = load_json_files(input_path, limit)
    
    # Convert to DataFrame
    flattened = []
    for data in all_data:
        # Handle both old format (io/utilization) and new format (io_summary/executor_summary)
        app_info = data.get('application_info', {})
        io_data = data.get('io', data.get('io_summary', {}).get('application_level', {}))
        util_data = data.get('utilization', data.get('executor_summary', {}))
        spill_data = data.get('spill_summary', {})

        # Extracts prior to the attempt-dedupe fix emit one stage row per
        # retry attempt, each carrying the full cross-attempt aggregate —
        # summing them multiplies spill/shuffle by the retry count. Keep one
        # row per stage_id and record the duplicate count as attempts so
        # per-attempt math (spill-aware partition sizing) stays correct on
        # both old and new extracts.
        _stages_in = data.get('stage_summary', {}).get('stages', [])
        _stages_dedup = {}
        for _s in _stages_in:
            if not isinstance(_s, dict):
                continue
            _sid = _s.get('stage_id')
            if _sid in _stages_dedup:
                _prev = _stages_dedup[_sid]
                _prev['attempts'] = max(_prev.get('attempts', 1), 1) + 1
                if _s.get('failure_reason') and not _prev.get('failure_reason'):
                    _prev['failure_reason'] = _s['failure_reason']
            else:
                _stages_dedup[_sid] = dict(_s)
                _stages_dedup[_sid].setdefault('attempts', 1)
        _stages_deduped = list(_stages_dedup.values())
        if 'stage_summary' in data:
            data = dict(data, stage_summary=dict(data['stage_summary'], stages=_stages_deduped))
        
        flat = {
            'application_id': data.get('application_id', app_info.get('app_id')),
            'application_name': data.get('application_name', app_info.get('application_name')),
            'job_id': app_info.get('job_id'),
            'total_run_duration_hours': data.get('total_run_duration_hours', app_info.get('total_run_duration_hours')),
            '_task_activity_raw': data.get('task_activity'),
            'disk_cache_written_gb': (data.get('disk_cache') or {}).get('disk_cache_written_gb', 0),
            '_failure_summary': data.get('failure_summary'),
            'io_total_input_gb': io_data.get('total_input_gb'),
            'io_total_output_gb': io_data.get('total_output_gb', 0),
            'io_total_shuffle_read_gb': io_data.get('total_shuffle_read_gb'),
            'io_total_shuffle_write_gb': io_data.get('total_shuffle_write_gb'),
            'avg_memory_utilization_percent': util_data.get('avg_memory_utilization_percent'),
            'avg_cpu_utilization_percent': util_data.get('avg_cpu_utilization_percent'),
            'idle_core_percentage': util_data.get('idle_core_percentage'),
            'total_memory_spilled_gb': spill_data.get('total_memory_spilled_gb'),
            'total_disk_spilled_gb': spill_data.get('total_disk_spilled_gb'),
            'max_stage_tasks': max((s.get('num_tasks', 0) for s in data.get('stage_summary', {}).get('stages', [])), default=0),
            'total_tasks': data.get('task_summary', {}).get('total_tasks', 0),
            'max_peak_memory_gb': util_data.get('max_peak_memory_gb', 0),
            'orig_executor_cores': int(data.get('spark_config', {}).get('spark.executor.cores', 0) or 0),
            'orig_executor_mem_gb': float(''.join(c for c in str(data.get('spark_config', {}).get('spark.executor.memory', '0g')).lower().replace('g','').replace('m','') if c.isdigit() or c == '.') or 0),
            'orig_executor_mem_gb': float(''.join(c for c in str(data.get('spark_config', {}).get('spark.executor.memory', '0g')).replace('G','g').replace('m','') if c.isdigit() or c == '.') or 0),
            'orig_total_executors': int(util_data.get('total_executors', 0) or 0),
            'total_task_execution_hours': util_data.get('total_task_execution_hours', 0),
            'max_stage_shuffle_write_gb': data.get('shuffle_data_summary', {}).get('max_stage_shuffle_write_gb', 0),
            'shuffle_fetch_wait_percent': io_data.get('shuffle_fetch_wait_percent', 0),
            'driver_result_gb': float(data.get('driver_metrics', {}).get('total_result_bytes_received_gb', 0) or 0),
            '_stages_raw': data.get('stage_summary', {}).get('stages', []),
            '_sql_executions_raw': data.get('sql_executions', []),
            '_executor_summary_raw': data.get('executor_summary', {}),
            '_spark_config_raw': data.get('spark_config', {}),
        }
        flattened.append(flat)
    
    df = pd.DataFrame(flattened)
    
    # Sanitize NaN values - replace with 0 for numeric columns
    df = df.fillna(0)
    
    # Separate apps with and without data (include shuffle-only workloads as "with data")
    has_data = (df['io_total_input_gb'] > 0) | (df['io_total_shuffle_read_gb'] > 0) | (df['io_total_shuffle_write_gb'] > 0)
    df_with_data = df[has_data].sort_values('io_total_input_gb', ascending=False).head(limit)
    df_no_data = df[~has_data].head(limit)
    
    log.info("Processing %d applications with data, %d with no input data", len(df_with_data), len(df_no_data))
    
    cost_recs = []
    perf_recs = []
    
    # Process applications with input data
    for _, row in df_with_data.iterrows():
        app_id = row.get('application_id', 'N/A')
        name = row.get('application_name', 'N/A')
        job_id = row.get('job_id')
        duration = float(row.get('total_run_duration_hours', 0) or 0)
        i_in_gb = float(row.get('io_total_input_gb', 0) or 0)
        i_out_gb = float(row.get('io_total_output_gb', 0) or 0)
        s_in_gb = float(row.get('io_total_shuffle_read_gb', 0) or 0)
        s_out_gb = float(row.get('io_total_shuffle_write_gb', 0) or 0)
        
        mem_pct = float(row.get('avg_memory_utilization_percent', 60.0) or 60.0)
        cpu_pct = float(row.get('avg_cpu_utilization_percent', 50.0) or 50.0)
        idle_pct = float(row.get('idle_core_percentage', 50.0) or 50.0)
        spill_gb = float(row.get('total_memory_spilled_gb', 0.0) or 0.0)
        disk_spill_gb = float(row.get('total_disk_spilled_gb', 0.0) or 0.0)
        max_stage_tasks = int(row.get('max_stage_tasks', 0) or 0)
        max_peak_mem_gb = float(row.get('max_peak_memory_gb', 0) or 0)
        orig_cores = int(row.get('orig_executor_cores', 0) or 0)
        orig_executor_mem_gb = float(row.get('orig_executor_mem_gb', 0) or 0)
        orig_executor_mem_gb = float(row.get('orig_executor_mem_gb', 0) or 0)
        orig_executors = int(row.get('orig_total_executors', 0) or 0)
        total_task_exec_hours = float(row.get('total_task_execution_hours', 0) or 0)
        max_stage_shuf_write = float(row.get('max_stage_shuffle_write_gb', 0) or 0)
        shuffle_fetch_wait_pct = float(row.get('shuffle_fetch_wait_percent', 0) or 0)
        
        # Source detection and per-task metrics for worker sizing
        _spark_config_raw = row.get('_spark_config_raw', {})
        _executor_summary_raw = row.get('_executor_summary_raw', {})
        is_ec2 = _is_ec2_source(_spark_config_raw)
        peak_mem_pct = float(_executor_summary_raw.get('max_memory_utilization_percent', 0) or 0)
        stages_raw = row.get('_stages_raw', [])
        max_shuffle_write_per_task_gb = max(
            (s.get('shuffle_write_gb', 0) / s['num_tasks']
             for s in stages_raw if s.get('num_tasks', 0) > 0),
            default=0
        )

        sh_ratio = _calculate_shuffle_ratio(i_in_gb, s_in_gb, s_out_gb)
        worker_type, worker_cfg = _select_worker_type(i_in_gb, sh_ratio, mem_pct, spill_gb, cpu_pct,
                                                      max_peak_mem_gb=max_peak_mem_gb, orig_cores=orig_cores, orig_mem_mb=int(orig_executor_mem_gb * 1024),
                                                      max_shuffle_write_per_task_gb=max_shuffle_write_per_task_gb,
                                                      peak_mem_pct=peak_mem_pct, is_ec2=is_ec2)

        # Large advisory (>=500MB) means large partitions — need 8c for memory headroom
        _src_adv = str(_spark_config_raw.get('spark.sql.adaptive.advisoryPartitionSizeInBytes', ''))
        if is_ec2 and worker_type == "Small" and 'MB' in _src_adv.upper():
            _adv_val = _parse_size_to_mb(_src_adv)
            if _adv_val >= 500:
                worker_type = "Medium"
                worker_cfg = {"vcpu": 8, "memory": 54}

        # Extreme spill+shuffle from large EC2 cluster: use Large (16c/108G) for max throughput
        if is_ec2 and orig_executors > 200 and spill_gb > 25000 and disk_spill_gb > 1000:
            worker_type = "Large"
            worker_cfg = {"vcpu": 16, "memory": 108}

        # If source uses broadcast > 256MB, upsize worker to safely hold broadcast tables
        _src_bc = str(_spark_config_raw.get('spark.sql.autoBroadcastJoinThreshold', ''))
        if _src_bc and _src_bc not in ('-1', 'None', ''):
            _bc_mb = 0
            if _src_bc.upper().endswith('MB'):
                _bc_mb = int(''.join(c for c in _src_bc[:-2] if c.isdigit()) or 0)
            elif _src_bc.lower().endswith('m'):
                _bc_mb = int(''.join(c for c in _src_bc[:-1] if c.isdigit()) or 0)
            if _bc_mb > 256 and worker_type == "Small":
                worker_type = "Medium"
                worker_cfg = {"vcpu": 8, "memory": 54}

        # Field-learned rules (EC2 -> Serverless migrations, 2026-09/10). Each
        # one is gated on evidence from the source run; notes explain any
        # change in bottleneck_warnings.
        _rule_notes = []
        _src_parts = int(_parse_size_to_bytes(_spark_config_raw.get('spark.sql.shuffle.partitions')) or 0)
        _src_mem_gb = _parse_size_to_gb(_spark_config_raw.get('spark.executor.memory'))
        _spill_free = (spill_gb + disk_spill_gb) <= 0.01 * max(s_in_gb + s_out_gb, 1)

        # Keep a proven Serverless shape on shuffle-serving-heavy jobs. Every
        # Serverless executor serves its own shuffle, so the host count is a
        # fetch-wait lever, not just a cost one, and the best shape is
        # job-specific: one 2.7 TB-read job went 192x8c -> 96x16c with
        # fetch-wait 79 -> 11 h and $10.12 -> $4.3, while another fetched
        # fastest on many 4c hosts. A source run that already serves its
        # shuffle cleanly (fetch-wait < 10%, no spill, busy cores) is the
        # evidence; the spill-free path below would otherwise pick 4c and
        # quadruple the serving hosts. Only blocks DOWNsizing the host.
        _proven_shape = (not is_ec2 and orig_cores in (8, 16) and orig_cores > worker_cfg["vcpu"]
                         and _src_mem_gb > 0 and s_in_gb >= 1000 and _spill_free
                         and shuffle_fetch_wait_pct < 10 and idle_pct <= 25)
        if _proven_shape:
            _rule_notes.append({
                'type': 'proven_shuffle_serving_shape',
                'severity': 'INFO',
                'message': (f'Kept the source executor shape {orig_cores}c/{int(round(_src_mem_gb))}g instead of '
                            f'{worker_cfg["vcpu"]}c: the source served {round(s_in_gb)} GB of shuffle with '
                            f'{round(shuffle_fetch_wait_pct, 1)}% fetch-wait and no spill. Smaller hosts multiply '
                            f'shuffle-serving hosts; A/B the shape before changing it.'),
                'recommendation': f'spark.executor.cores={orig_cores}',
                'affected_stages': [],
            })
            worker_type = "Medium" if orig_cores == 8 else "Large"
            worker_cfg = {"vcpu": orig_cores, "memory": int(round(_src_mem_gb))}

        shuffle_data_gb = max(s_in_gb, s_out_gb)
        shuffle_bytes = shuffle_data_gb * 1024 * 1024 * 1024
        has_shuffle = shuffle_data_gb > 0
        
        # Custom partition calculation
        def auto_tune_custom(shuffle_bytes, max_executors):
            # Adjust target partition size based on memory utilization
            # High memory pressure -> smaller partitions to reduce per-task memory
            if mem_pct > 90:
                target_mib = min(target_partition_size_mib, 128)
            elif mem_pct > 85:
                target_mib = min(target_partition_size_mib, 256)
            else:
                target_mib = target_partition_size_mib
            if shuffle_bytes > 0:
                partitions = max(2, int((shuffle_bytes / (target_mib * 1024 * 1024)) + 0.5))
            else:
                # Scale by input size (128MB per partition) instead of flat 200
                partitions = max(2, min(200, int(i_in_gb / 0.128)))
            if partitions % 2 != 0:
                partitions += 1
            return partitions, target_mib

        def cap_partitions(partitions, max_executors):
            """Cap partitions based on executor IO concurrency, with a
            data volume floor to prevent oversized partitions.
            
            Key constraint: partitions must keep data per partition ≤ 1 GB
            to minimize IOPS pressure (fewer blocks = fewer I/O operations
            for shuffle serving). The io_ceiling only applies when partition
            size would remain safe (≤ 1 GB)."""
            io_ceiling = max(200, max_executors * 8)
            # Data floor: ensure partitions don't exceed 3x memory per core
            mem_per_core = worker_cfg["memory"] / worker_cfg["vcpu"]
            max_gb_per_part = mem_per_core * 3
            data_floor = max(2, int((s_in_gb + s_out_gb) / max_gb_per_part)) if max_gb_per_part > 0 else 200
            
            # IOPS-aware floor: target ~5 GB raw shuffle per partition
            # (raw shuffle wire bytes are ~5× in-memory size, so 5 GB raw ≈ 1 GB in-memory)
            # This keeps shuffle block count low for better IOPS performance
            peak_shuffle_gb = max(s_in_gb, s_out_gb)
            iops_floor = int(math.ceil(peak_shuffle_gb / 5.0)) if peak_shuffle_gb > 0 else 0
            
            # Spill override: if spill is significant relative to shuffle/input,
            # partitions are undersized — don't cap them down
            total_data_gb = max(s_in_gb + s_out_gb, 1)
            spill_ratio = spill_gb / total_data_gb
            if spill_ratio > 0.5:  # spill > 50% of data volume
                # Preserve higher partitions but cap at total vCPU capacity
                spill_ceiling = max(io_ceiling, max_executors * worker_cfg["vcpu"])
                partitions = max(data_floor, max(iops_floor, min(partitions, spill_ceiling)))
            elif mem_pct > 85:  # high memory pressure
                # Allow more partitions to reduce per-task memory, cap at total vCPU
                mem_ceiling = max(io_ceiling, max_executors * worker_cfg["vcpu"])
                partitions = max(data_floor, max(iops_floor, min(partitions, mem_ceiling)))
            elif mem_pct < 70 and idle_pct > 50:  # over-provisioned, low memory pressure
                # Fewer partitions reduces scheduling overhead, cap at half total vCPU
                low_mem_ceiling = max(io_ceiling, max_executors * worker_cfg["vcpu"] // 2)
                partitions = max(data_floor, max(iops_floor, min(partitions, low_mem_ceiling)))
            else:
                # Apply: at least the data floor and IOPS floor, at most the IO ceiling
                partitions = max(data_floor, max(iops_floor, min(partitions, io_ceiling)))
            if partitions % 2 != 0:
                partitions += 1
            return partitions
        
        # --- WindowGroupLimit skew detection ---
        duration_min_raw = duration * 60
        window_skew_findings = _detect_window_group_limit_skew(stages_raw, duration_min_raw)
        window_coalesce_regression = _detect_window_group_limit_coalesce_regression(
            stages_raw, row.get('_sql_executions_raw', []), row.get('_executor_summary_raw', {}))

        # Cost-optimized
        max_exec_cost_init, min_exec_cost = _compute_exec_limits(
            i_in_gb, worker_cfg["vcpu"], 0, mem_pct, cpu_pct, idle_pct, spill_gb, mode="cost",
            orig_executors=orig_executors, orig_cores=orig_cores, orig_mem_mb=int(orig_executor_mem_gb * 1024),
            total_task_exec_hours=total_task_exec_hours, duration_hours=duration, stages=stages_raw, is_ec2_source=is_ec2,
        )
        sp_cost, target_mib_cost = auto_tune_custom(shuffle_bytes, max_exec_cost_init)
        max_exec_cost, min_exec_cost = _compute_exec_limits(
            i_in_gb, worker_cfg["vcpu"], sp_cost, mem_pct, cpu_pct, idle_pct, spill_gb, mode="cost",
            orig_executors=orig_executors, orig_cores=orig_cores, orig_mem_mb=int(orig_executor_mem_gb * 1024),
            total_task_exec_hours=total_task_exec_hours, duration_hours=duration, stages=stages_raw, is_ec2_source=is_ec2,
        )
        sp_cost = cap_partitions(sp_cost, max_exec_cost)

        # EMR Serverless: never reduce partitions below 1000 (EMR default + AQE coalesces down)
        # Applies to all paths — target is always Serverless
        sp_cost = max(1000, sp_cost)

        # Bump up worker size if too many executors (shuffle coordination overhead)
        # Always go Small→Medium→Large (never skip Medium)
        _is_rule2_spill = is_ec2 and orig_executors > 150 and sh_ratio < 800 and spill_gb > 5000
        if is_ec2 and max_exec_cost > 70 and worker_type == "Small" and not _is_rule2_spill:
            worker_type = "Medium"
            worker_cfg = {"vcpu": 8, "memory": 54}
            max_exec_cost = max(3, max_exec_cost * 4 // 8)  # preserve total cores
            min_exec_cost = max(1, min(max_exec_cost, max(3, max_exec_cost // 3)))
        if is_ec2 and max_exec_cost > 100 and worker_type == "Medium":
            worker_type = "Large"
            worker_cfg = {"vcpu": 16, "memory": 108}
            max_exec_cost = max(2, max_exec_cost * 8 // 16)  # preserve total cores
            min_exec_cost = max(1, min(max_exec_cost - 2, max(5, max_exec_cost // 3)))

        # Serverless path: bump worker size based on actual shuffle/spill metrics.
        # Serverless event logs have accurate metrics — use them directly.
        if not is_ec2:
            _total_shuffle_gb = s_in_gb + s_out_gb
            _orig_vcpu = worker_cfg["vcpu"]
            if (_total_shuffle_gb > 15000 or spill_gb > 50000) and worker_type != "Large":
                worker_type = "Large"
                worker_cfg = {"vcpu": 16, "memory": 108}
                max_exec_cost = max(2, max_exec_cost * _orig_vcpu // 16)
                min_exec_cost = max(1, min(max_exec_cost - 2, max(5, max_exec_cost // 3)))
            elif (_total_shuffle_gb > 5000 or spill_gb > 10000) and worker_type == "Small":
                worker_type = "Medium"
                worker_cfg = {"vcpu": 8, "memory": 54}
                max_exec_cost = max(2, max_exec_cost * 4 // 8)
                min_exec_cost = max(1, min(max_exec_cost - 2, max(5, max_exec_cost // 3)))

        # Serverless path: right-size partitions and executors from actual metrics
        if not is_ec2 and stages_raw:
            _per_task_mem_gb = worker_cfg["memory"] * 0.6 / worker_cfg["vcpu"]
            # Find peak stage shuffle (max of write and read)
            _peak_shuf_w = max((s.get("shuffle_write_gb", 0) or 0) for s in stages_raw)
            _peak_shuf_r = max((s.get("shuffle_read_gb", 0) or 0) for s in stages_raw)
            _peak_shuf = max(_peak_shuf_w, _peak_shuf_r)

            # Partition sizing: target zero spill (partition fits in per-task memory)
            # Use 70% of per-task memory for build side hash table headroom
            # Size from the full sort footprint: what spilled PLUS what fit in
            # memory (spill alone undercounts; shuffle bytes alone ignore the
            # decompression/sort expansion that causes the spill — a window
            # sort reading 94G/attempt spilled 8.5T at 1000 partitions, and
            # shuffle-based sizing said 1000 was fine).
            # parts = p0 + spill_per_attempt/(per_task_mem*0.7) — i.e. current
            # partitions handle the in-memory share, spill needs extra ones.
            # Field-validated: 8.5T-spill window stage on 8c/54G → 4016 ≈ the
            # proven 4000-partition fix (30min, no fetch-fail retries).
            _serverless_spill_override = False
            _spill_extra_parts = 0
            # Spill boost requires evidence of HARM, not just volume: only
            # stages that spilled AND failed (fetch-fail/executor-death
            # retry loops) get their sort footprint sized into partitions.
            # Steady-state spill on succeeding stages is the workload's
            # proven operating point (steady-spill class: 6-14x data
            # moved and wins on big workers) — boosting those inflated proven
            # 1000-partition configs to 8-11k.
            # Memory spill is the uncompressed sort footprint; disk spill is
            # the same bytes after compression — use mem, fall back to disk
            # only when mem wasn't reported.
            _spill_per_attempt = max(
                (((s.get("mem_spill_gb") or s.get("memory_spill_gb") or 0)
                  or (s.get("disk_spill_gb", 0) or 0))
                 / max(s.get("attempts", 1) or 1, 1)
                 for s in stages_raw if s.get("failure_reason")),
                default=0)
            if spill_gb > _peak_shuf and _peak_shuf > 100:
                _spill_extra_parts = int(math.ceil(
                    _spill_per_attempt / (_per_task_mem_gb * 0.7)))
                if _spill_extra_parts > 0:
                    sp_cost = sp_cost + _spill_extra_parts
                    _serverless_spill_override = True

            # Executor floor: disk throughput must deliver peak stage IO in 15 min
            _peak_disk_io = _peak_shuf_w + _peak_shuf_r
            _disk_throughput = 0.244  # GB/s per executor
            if _peak_disk_io > 1000:
                _target_stage_sec = 900  # 15 min
                _n_disk = int(math.ceil(_peak_disk_io / (_target_stage_sec * _disk_throughput)))
                if _n_disk > max_exec_cost:
                    max_exec_cost = _n_disk
                    min_exec_cost = max(1, min(max_exec_cost - 2, max(5, max_exec_cost // 3)))

        # Stage-level efficiency: no single stage should take > 60min
        # Uses total_task_time_sec (sum of all task exec times) as total work
        # Apply 0.85x factor for I/O-bound stages (Serverless NVMe is faster than EC2)
        if is_ec2 and stages_raw:
            max_stage = max(stages_raw, key=lambda s: s.get('total_task_time_sec', 0) or 0)
            max_stage_work = max_stage.get('total_task_time_sec', 0) or 0
            # I/O-bound heuristic: stage has shuffle or spill
            stage_has_io = (max_stage.get('shuffle_read_gb', 0) or 0) + (max_stage.get('disk_spill_gb', 0) or 0) > 10
            speedup = 0.85 if stage_has_io else 1.0
            adjusted_work = max_stage_work * speedup
            if adjusted_work > 0:
                target_cores = max_exec_cost * worker_cfg["vcpu"]
                predicted_stage_sec = adjusted_work / target_cores
                if predicted_stage_sec > 1800:  # would take > 30min
                    needed_cores = adjusted_work / 1800
                    needed_exec = int(needed_cores / worker_cfg["vcpu"]) + 1
                    max_exec_cost = needed_exec
                    min_exec_cost = max(1, min(max_exec_cost - 2, max(5, max_exec_cost // 3)))

        # EC2 source: re-derive partitions from PEAK-STAGE shuffle and couple them
        # to the final executor budget. Sizing from total shuffle bytes overshoots
        # by roughly the stage count (verified: 5250 partitions on 82×16c Large =
        # 4-5 waves/stage across 250+ sequential stages → shuffle-fetch congestion
        # collapse, 75% of executor time in fetch-wait, MetadataFetchFailed storms,
        # 301min vs 25min for the same job at ≤1 wave). AQE coalesces each stage
        # down from this ceiling, so the largest stage is what must fit.
        def _ec2_partition_budget(max_exec):
            _peak_r = max(((s.get("shuffle_read_gb", 0) or 0) for s in stages_raw), default=0)
            _peak_w = max(((s.get("shuffle_write_gb", 0) or 0) for s in stages_raw), default=0)
            peak_shuf_gb = max(_peak_r, _peak_w)
            if peak_shuf_gb <= 0:
                return None
            # Target ~5 GB raw shuffle per partition (≈ 1 GB in-memory)
            # Raw shuffle bytes overstate in-memory footprint by ~5× because
            # shuffle records are typically 500-1000 bytes vs 5-15 KB rows.
            target_gb = 5.0
            parts = int(math.ceil(peak_shuf_gb / target_gb))
            # Spill floor: largest stage's partition must fit in per-task memory
            per_task_mem_gb = worker_cfg["memory"] * 0.6 / worker_cfg["vcpu"]
            spill_floor = int(math.ceil(peak_shuf_gb / (per_task_mem_gb * 0.7)))
            # Wave cap: never more than 2 waves per stage. If the spill floor
            # needs more partitions than 2 waves allow, raise executors —
            # never trade spill safety for wave stacking.
            if spill_floor > 2 * max_exec * worker_cfg["vcpu"]:
                max_exec = int(math.ceil(spill_floor / (2.0 * worker_cfg["vcpu"])))
            wave_cap = 2 * max_exec * worker_cfg["vcpu"]
            parts = max(1000, min(max(parts, spill_floor), wave_cap))
            if parts % 2 != 0:
                parts += 1
            return parts, max_exec

        # Shuffle-serving floor — executors double as shuffle servers, and the
        # two roles scale differently: compute capacity scales with CORES, but
        # shuffle serving scales with HOSTS (every concurrently-running reducer
        # holds fetch streams open to every map host, so each host must re-serve
        # its share of total shuffle write under full fan-in). A spill-discounted
        # compute answer can be correct on cores yet collapse on serving.
        #
        # The floor has TWO terms, because serving fails two different ways:
        #
        # DISK term — fleet disk bandwidth must sustain the peak-stage IO
        # rate. Per-host capacity is the worker shape's best shuffle_optimized
        # tier (see _DISK_THROUGHPUT_TIERS; 8c caps at
        # 0.25 GB/s at ANY disk size, 16c reaches 0.5 at 1000G, 32c 1.0 at
        # 2000G). Tier-aware calibration (replica benchmark matrix, 7 cells):
        # every config at ~31 MiB/s/vCPU fleet disk bandwidth ran healthy,
        # every config below ran degraded-to-collapsed, ordering exactly by
        # this metric. The previous flat 0.04 GB/s/host constant conflated
        # this term with fan-in and over-floored healthy fleets (production
        # 16c@1000G ran clean at 0.10 GB/s/host, 2.5x that constant).
        #
        # NETWORK fan-in term — connections x per-connection volume
        # saturating Netty/TCP, independent of disk. Calibration (~14-17TB
        # shuffle write, many sub-100KB blocks): 0.057 GB/s/host → congestion
        # collapse (301min, 75% fetch-wait); 0.033 → healthy. Ceiling 0.04.
        # Applied ONLY on evidence of fan-in distress (source fetch-wait >10%
        # or FetchFailed retries) — the PR #191 harm-gate pattern. Without
        # the gate this term masquerades as a disk limit and inflates floors
        # on jobs whose own runs prove serving is fine (a healthy replica at 8.4%
        # fetch-wait was floored 27→31 for nothing).
        SAFE_SERVING_GBPS = 0.04
        _serve_target_cost_h = duration
        _serve_target_perf_h = (max(duration * 0.25, min(duration, 20.0 / 60.0))
                                if is_ec2 else duration)

        # Peak-stage serving demand (GB/s): the rate the fleet must sustain.
        # Only stages that are a meaningful share of the job bind the floor —
        # a short burst (e.g. 1TB in 49s inside a 38min job) doubling in
        # length is invisible at job level, but sizing the fleet to preserve
        # its rate inflated one migration fixture's fleet by 80%. Stages
        # shorter than 5% of the job (or 120s) size nothing; if they slow
        # down on the new fleet, the job-level cost is by construction <5%.
        _min_binding_sec = max(120.0, (duration or 0) * 3600 * 0.05)
        _peak_io_gbps = 0.0
        for _s in (stages_raw or []):
            _dur = _s.get("duration_sec") or 0
            if _dur < _min_binding_sec:
                continue
            _io = ((_s.get("shuffle_read_gb") or 0)
                   + (_s.get("shuffle_write_gb") or 0)
                   + (_s.get("disk_spill_gb") or 0))
            _peak_io_gbps = max(_peak_io_gbps, _io / _dur)

        _fanin_evidence = (shuffle_fetch_wait_pct > 10
                           or any("FetchFailed" in (s.get("failure_reason") or "")
                                  for s in (stages_raw or [])))

        def _serving_floor(target_h):
            if s_out_gb <= 1000 or target_h <= 0:
                return 0
            avg_gbps = s_out_gb / (target_h * 3600)
            demand = max(_peak_io_gbps, avg_gbps)
            best_tier_gbps = _disk_tiers_for_vcpu(worker_cfg["vcpu"])[0][1]
            disk_hosts = int(math.ceil(demand * 1.5 / best_tier_gbps))
            net_hosts = (int(math.ceil(avg_gbps / SAFE_SERVING_GBPS))
                         if _fanin_evidence else 0)
            return max(disk_hosts, net_hosts)

        _floor_cost = _serving_floor(_serve_target_cost_h)
        if _floor_cost > max_exec_cost:
            max_exec_cost = _floor_cost
            min_exec_cost = max(1, min(max_exec_cost - 2, max(5, max_exec_cost // 3)))

        if is_ec2 and stages_raw:
            _budget = _ec2_partition_budget(max_exec_cost)
            if _budget:
                sp_cost, _new_max = _budget
                if _new_max != max_exec_cost:
                    max_exec_cost = _new_max
                    min_exec_cost = max(1, min(max_exec_cost - 2, max(5, max_exec_cost // 3)))

        # Account for EC2 spill conservatively: Serverless has more memory per core
        # and AQE reduces spill, but not to zero. Use 10% of observed spill as safety floor.
        _eff_disk_spill = disk_spill_gb * (0.1 if is_ec2 else 1.0)
        # Never ask for more cores than the job can keep busy.
        max_exec_cost, min_exec_cost, _cut_cost = _bound_by_task_demand(
            max_exec_cost, min_exec_cost, worker_cfg["vcpu"], stages_raw)
        executor_disk_cost = _calculate_executor_disk(
            s_out_gb, _eff_disk_spill, max_exec_cost,
            worker_vcpu=worker_cfg["vcpu"],
            stages=stages_raw, fetch_wait_pct=shuffle_fetch_wait_pct)
        # Performance-optimized
        max_exec_perf_init, min_exec_perf = _compute_exec_limits(
            i_in_gb, worker_cfg["vcpu"], 0, mem_pct, cpu_pct, idle_pct, spill_gb, mode="performance",
            orig_executors=orig_executors, orig_cores=orig_cores, orig_mem_mb=int(orig_executor_mem_gb * 1024),
            total_task_exec_hours=total_task_exec_hours, duration_hours=duration, stages=stages_raw, is_ec2_source=is_ec2,
        )
        sp_perf, target_mib_perf = auto_tune_custom(shuffle_bytes, max_exec_perf_init)
        max_exec_perf, min_exec_perf = _compute_exec_limits(
            i_in_gb, worker_cfg["vcpu"], sp_perf, mem_pct, cpu_pct, idle_pct, spill_gb, mode="performance",
            orig_executors=orig_executors, orig_cores=orig_cores, orig_mem_mb=int(orig_executor_mem_gb * 1024),
            total_task_exec_hours=total_task_exec_hours, duration_hours=duration, stages=stages_raw, is_ec2_source=is_ec2,
        )
        sp_perf = cap_partitions(sp_perf, max_exec_perf)
        # EMR Serverless: never reduce partitions below 1000 (target is always Serverless)
        sp_perf = max(1000, sp_perf)
        # Spill-aware partition sizing applies to perf mode too — the sort
        # footprint is a property of the data, not the optimization goal.
        if not is_ec2 and stages_raw and _serverless_spill_override:
            sp_perf = sp_perf + _spill_extra_parts
        # Stage-level efficiency for perf mode: no stage > 30min
        if is_ec2 and stages_raw:
            max_stage_p = max(stages_raw, key=lambda s: s.get('total_task_time_sec', 0) or 0)
            max_work_p = max_stage_p.get('total_task_time_sec', 0) or 0
            stage_io_p = (max_stage_p.get('shuffle_read_gb', 0) or 0) + (max_stage_p.get('disk_spill_gb', 0) or 0) > 10
            adjusted_p = max_work_p * (0.85 if stage_io_p else 1.0)
            if adjusted_p > 0:
                target_cores_p = max_exec_perf * worker_cfg["vcpu"]
                if adjusted_p / target_cores_p > 1800:  # > 30min
                    needed_exec_p = int((adjusted_p / 1800) / worker_cfg["vcpu"]) + 1
                    max_exec_perf = needed_exec_p
                    min_exec_perf = max(1, min(max_exec_perf - 2, max(5, max_exec_perf // 3)))
        # Shuffle-serving floor for perf mode (see cost path above; perf
        # targets a faster wall-clock, so it needs proportionally more hosts)
        _floor_perf = _serving_floor(_serve_target_perf_h)
        if _floor_perf > max_exec_perf:
            max_exec_perf = _floor_perf
            min_exec_perf = max(1, min(max_exec_perf - 2, max(5, max_exec_perf // 3)))
        # Couple perf partitions to the perf executor budget (see cost path above)
        if is_ec2 and stages_raw:
            _budget_p = _ec2_partition_budget(max_exec_perf)
            if _budget_p:
                sp_perf, _new_max_p = _budget_p
                if _new_max_p != max_exec_perf:
                    max_exec_perf = _new_max_p
                    min_exec_perf = max(1, min(max_exec_perf - 2, max(5, max_exec_perf // 3)))
        max_exec_perf, min_exec_perf, _cut_perf = _bound_by_task_demand(
            max_exec_perf, min_exec_perf, worker_cfg["vcpu"], stages_raw)
        executor_disk_perf = _calculate_executor_disk(
            s_out_gb, _eff_disk_spill, max_exec_perf,
            worker_vcpu=worker_cfg["vcpu"],
            stages=stages_raw, fetch_wait_pct=shuffle_fetch_wait_pct,
            mode="performance")

        # Partition ceilings. Raising shuffle partitions shrinks every shuffle
        # block (block = bytes / (maps x reducers)), and on Serverless, where
        # each executor serves its own shuffle, small blocks are what makes a
        # reduce stage fetch-bound. Both ceilings keep the 1000 floor above.
        _src_mem_per_core = _src_mem_gb / orig_cores if orig_cores > 0 else 0
        _rec_mem_per_core = worker_cfg["memory"] / worker_cfg["vcpu"]

        def _even(p):
            return max(1000, p - (p % 2))

        # 1) A spill-free source already proves its partition count fits in
        #    memory; going higher only shrinks blocks. Applies when the target
        #    has at least the source's memory per core. Field evidence: a
        #    spill-free 1000-partition run was re-recommended at 2748.
        if (_spill_free and _src_parts >= 1000 and _src_mem_per_core > 0
                and _rec_mem_per_core >= _src_mem_per_core * 0.95
                and max(sp_cost, sp_perf) > _src_parts):
            _rule_notes.append({
                'type': 'spill_free_partition_ceiling',
                'severity': 'INFO',
                'message': (f'Shuffle partitions capped at the source\'s {_src_parts}: the source ran without '
                            f'spill, so more partitions would only shrink shuffle blocks (cost mode had '
                            f'{sp_cost}, performance {sp_perf}).'),
                'recommendation': f'spark.sql.shuffle.partitions={_src_parts}',
                'affected_stages': [],
            })
            sp_cost = _even(min(sp_cost, _src_parts))
            sp_perf = _even(min(sp_perf, _src_parts))

        # 2) Fetch-bound reduce stages: no partition count that would push their
        #    average block under MIN_SHUFFLE_BLOCK_KB (see
        #    _fetch_bound_partition_ceiling). Needs the extractor's per-stage
        #    fetch fields; dormant on older extractions.
        _fetch_ceiling = _fetch_bound_partition_ceiling(stages_raw, _src_parts)
        if _fetch_ceiling is not None and max(sp_cost, sp_perf) > _fetch_ceiling:
            _rule_notes.append({
                'type': 'fetch_bound_small_blocks',
                'severity': 'MEDIUM',
                'message': (f'Fetch-bound reduce stage(s) (>40% of task time in fetch-wait): partitions capped at '
                            f'{max(1000, _fetch_ceiling)} to keep average shuffle blocks >= {MIN_SHUFFLE_BLOCK_KB} KB '
                            f'(cost mode had {sp_cost}, performance {sp_perf}). Fetch-wait on Serverless is also '
                            f'shaped by host count; A/B the executor shape.'),
                'recommendation': f'spark.sql.shuffle.partitions<={max(1000, _fetch_ceiling)}',
                'affected_stages': [],
            })
            sp_cost = _even(min(sp_cost, _fetch_ceiling))
            sp_perf = _even(min(sp_perf, _fetch_ceiling))

        # 3) Huge map count: blocks = bytes / (maps x reducers), so with 100K+
        #    map tasks no spill-safe reducer count keeps local-disk blocks near
        #    MIN_SHUFFLE_BLOCK_KB (80 KB at 230K maps would need ~100 reducers).
        #    Raising partitions to fix the source's spill is what shrinks them.
        #    Serverless storage serves the shuffle instead of each executor and
        #    is the measured fix; it stays opt-in (--serverless-storage), so
        #    without the flag this only explains the risk.
        _max_map_tasks = max((s.get('num_tasks', 0) or 0 for s in (stages_raw or [])
                              if (s.get('shuffle_write_gb') or 0) > 0), default=0)
        _peak_read_gb = max(((s.get('shuffle_read_gb') or 0) for s in (stages_raw or [])), default=0)
        _pred_block_kb = (_peak_read_gb * 1024 * 1024 / (_max_map_tasks * min(sp_cost, sp_perf))
                          if _max_map_tasks > 0 else None)
        _huge_map_small_blocks = (_max_map_tasks >= HUGE_MAP_TASKS and _peak_read_gb >= 100
                                  and _pred_block_kb is not None and _pred_block_kb < MIN_SHUFFLE_BLOCK_KB)
        _disk_cache_gb = float(row.get('disk_cache_written_gb', 0.0) or 0.0)
        _ss_footprint_gb = s_out_gb + disk_spill_gb + _disk_cache_gb
        _ss_blocked = _ss_ineligible_reasons(_spark_config_raw, duration, worker_cfg["vcpu"])
        _ss_within_limits = (_ss_footprint_gb <= SS_MAX_JOB_FOOTPRINT_GB
                             and _max_map_tasks <= SS_MAX_MAP_TASKS_PER_SHUFFLE
                             and not _ss_blocked)
        # A source that spilled at Spark's default 200 (or its own small count)
        # and is re-recommended at >=5x the partitions spills no more: measured
        # 6.7 TB spill at 200 -> 0 at 1000 and 2000 on the job above.
        _huge_map_scan = _huge_map_small_blocks and any(
            (st.get('num_tasks', 0) or 0) == _max_map_tasks and (st.get('input_gb') or 0) > 0
            and (st.get('shuffle_write_gb') or 0) > 0 for st in (stages_raw or []))
        _spill_from_partitions = (_huge_map_small_blocks and not _spill_free
                                  and min(sp_cost, sp_perf) >= 5 * (_src_parts or 200))
        if _huge_map_small_blocks:
            _maps_ok = _max_map_tasks <= SS_MAX_MAP_TASKS_PER_SHUFFLE
            if _ss_blocked:
                _ss_text = ('Serverless storage is not available for this job: ' + '; '.join(_ss_blocked) + '.')
                _ss_rec = 'serverless storage not eligible for this job'
            elif _ss_within_limits:
                _ss_text = ('Use serverless storage: spark.aws.serverlessStorage.enabled=true and remove every '
                            'spark.emr-serverless.*disk* key (within its limits: '
                            f'{round(_ss_footprint_gb)} GB shuffle write + disk spill + disk cache <= {SS_MAX_JOB_FOOTPRINT_GB} GB '
                            'per job run, '
                            f'{_max_map_tasks} map tasks <= {SS_MAX_MAP_TASKS_PER_SHUFFLE}).')
                _ss_rec = 'spark.aws.serverlessStorage.enabled=true'
            else:
                _ss_text = ('Serverless storage is over its limits here '
                            f'({round(_ss_footprint_gb)} GB shuffle write + disk spill + disk cache vs {SS_MAX_JOB_FOOTPRINT_GB} GB '
                            f'per job run, {_max_map_tasks} map '
                            f'tasks vs {SS_MAX_MAP_TASKS_PER_SHUFFLE}); reduce the map-side task count at the source '
                            '(fewer, larger input files) instead.')
                _ss_rec = 'reduce map-side task count'
            _rule_notes.append({
                'type': 'huge_map_count_small_blocks',
                'severity': 'HIGH',
                'message': (f'{_max_map_tasks} map tasks x {min(sp_cost, sp_perf)} reducers gives ~{_pred_block_kb:.1f} KB '
                            f'shuffle blocks on the {round(_peak_read_gb)} GB reduce stage; on local disk such stages run '
                            f'at >90% fetch-wait, and more partitions make it worse. {_ss_text}'),
                'recommendation': _ss_rec,
                'affected_stages': [],
            })

        # Build base metrics
        base_metrics = {
            "input_gb": round(i_in_gb, 2),
            "input_gib": _gb_to_gib(i_in_gb),
            "shuffle_read_gb": round(s_in_gb, 2),
            "shuffle_write_gb": round(s_out_gb, 2),
            "shuffle_total_gb": round(s_in_gb + s_out_gb, 2),
            "shuffle_ratio_percent": sh_ratio,
            "duration_hours": round(duration, 2),
            "avg_memory_utilization_percent": round(mem_pct, 2),
            "avg_cpu_utilization_percent": round(cpu_pct, 2),
            "idle_core_percentage": round(idle_pct, 2),
            "total_memory_spilled_gb": round(spill_gb, 2),
        }
        
        # Build Spark configs
        driver_result_gb = float(row.get('driver_result_gb', 0) or 0)

        def _driver_sizing(partitions, max_exec, shuffle_gb):
            """Scale driver based on coordination overhead and collect volume."""
            # Collect-heavy jobs OOM the driver regardless of cluster-side
            # coordination signals: results accumulate in the driver heap
            # (replicated: 15 parallel toPandas/collect killed a 14G driver;
            # 54G peaked at 34.9G on the same job). Size the driver so
            # aggregate collected results fit within ~25% of heap. The
            # source's proven driver is the floor — never recommend below a
            # driver tier that already worked.
            if partitions > 10000 or max_exec > 500 or shuffle_gb > 10000 or driver_result_gb > 13:
                cores, mem = 16, 108
            elif partitions > 2000 or max_exec > 100 or shuffle_gb > 2000 or driver_result_gb > 2:
                cores, mem = 8, 54
            elif partitions > 500 or max_exec > 50 or shuffle_gb > 500 or driver_result_gb > 0.5:
                cores, mem = 4, 27
            else:
                cores, mem = 4, 14
            _src_dmem = _parse_size_to_gb(_spark_config_raw.get('spark.driver.memory', '0'))
            if _src_dmem > mem and not is_ec2:
                _src_dcores = int(_spark_config_raw.get('spark.driver.cores', 0) or 0)
                cores, mem = max(cores, _src_dcores), int(_src_dmem)
            return cores, mem

        def _driver_disk_sizing(total_tasks):
            """Scale driver disk based on total task count to prevent event log disk pressure."""
            if total_tasks > 500000:
                return "100G"
            elif total_tasks > 100000:
                return "50G"
            else:
                return None

        total_tasks = int(row.get('total_tasks', 0) or 0)

        def _driver_max_result_size(shuffle_gb, partitions, input_gb, driver_mem_gb):
            """Scale driver maxResultSize as 25% of driver memory.
            Only set when data volume suggests default 1G may be insufficient."""
            total_data = shuffle_gb + input_gb
            if total_data > 1000 or partitions > 200:
                return f"{max(2, driver_mem_gb // 4)}g"
            else:
                return None  # default 1g is fine

        def _should_disable_broadcast(stages, spark_config, total_shuffle_write_gb, driver_mem_gb):
            """Detect if broadcast joins should be disabled.
            Only triggers when a stage failed with maxResultSize, shows the
            collect-to-driver pattern, AND projected total exceeds 50% of driver memory.
            """
            import re
            if not stages:
                return False
            abjt = spark_config.get('spark.sql.autoBroadcastJoinThreshold', '')
            if str(abjt) == '-1':
                return False
            for st in stages:
                reason = st.get('failure_reason', '') or ''
                if ('maxResultSize' in reason
                    and st.get('shuffle_read_gb', 0) > 1.0
                    and st.get('shuffle_write_gb', 0) == 0
                    and st.get('input_gb', 0) == 0):
                    match = re.search(r"(\d+) tasks \(([\d.]+) (GiB|MiB)", reason)
                    if match:
                        tasks_at_failure = int(match.group(1))
                        size_gb = float(match.group(2))
                        if match.group(3) == 'MiB':
                            size_gb /= 1024
                        total_tasks = st.get('num_tasks', tasks_at_failure)
                        projected_gb = (size_gb / max(tasks_at_failure, 1)) * total_tasks
                        if projected_gb > driver_mem_gb * 0.5:
                            return True
                    else:
                        return True
            return False

        def build_spark_cfg(max_exec, min_exec, sp, executor_disk, vcpu_override=None, mem_override=None, cfg_mode="cost"):
            d_cores, d_mem = _driver_sizing(sp, max_exec, s_in_gb + s_out_gb)
            driver_disk = _driver_disk_sizing(total_tasks)
            vcpu = vcpu_override or worker_cfg["vcpu"]
            mem = mem_override or worker_cfg["memory"]
            _adv_raw = _spark_config_raw.get('spark.sql.adaptive.advisoryPartitionSizeInBytes')
            _adv_bytes_for_mpb = _parse_size_to_bytes(_adv_raw)
            cfg = {
                "spark.driver.cores": str(d_cores),
                "spark.driver.memory": f"{d_mem}G",
                "spark.executor.cores": str(vcpu),
                "spark.executor.memory": f"{mem}g",
                "spark.dynamicAllocation.enabled": "true",
                "spark.sql.adaptive.enabled": "true",
                "spark.sql.adaptive.coalescePartitions.parallelismFirst": "false",
                "spark.sql.files.maxPartitionBytes": _max_partition_bytes(i_in_gb, _adv_bytes_for_mpb),
                **({"spark.emr-serverless.executor.disk": executor_disk,
                "spark.emr-serverless.executor.disk.type": "shuffle_optimized"} if executor_disk else {}),
                "spark.sql.shuffle.partitions": str(sp),
                "spark.dynamicAllocation.maxExecutors": str(max_exec),
                "spark.dynamicAllocation.minExecutors": str(min_exec),
                "spark.dynamicAllocation.initialExecutors": str(min_exec),
            }
            if driver_disk:
                cfg["spark.emr-serverless.driver.disk"] = driver_disk
            max_result = _driver_max_result_size(s_in_gb + s_out_gb, sp, i_in_gb, d_mem)
            if max_result:
                cfg["spark.driver.maxResultSize"] = max_result
            # Detect broadcast-induced maxResultSize failures:
            # A stage that reads shuffle, writes nothing (collect to driver),
            # Broadcast: only override when explicitly needed
            # Setting broadcastJoinThreshold explicitly causes AQE re-optimization overhead
            # at every stage boundary (confirmed: 6x regression on TPC-DS q92 with 30m vs not set)
            if _should_disable_broadcast(stages_raw, _spark_config_raw, s_out_gb, d_mem):
                cfg["spark.sql.autoBroadcastJoinThreshold"] = "-1"
            # else: don't set — let EMR/AQE handle dynamically
            # Advisory partition size: compute safe value based on per-task memory
            adv = _spark_config_raw.get('spark.sql.adaptive.advisoryPartitionSizeInBytes')
            per_task_mem_gb = worker_cfg["memory"] * 0.6 / worker_cfg["vcpu"]
            
            # Determine if spill is significant relative to shuffle volume
            shuffle_total_gb = max(s_in_gb + s_out_gb, 1)
            spill_ratio = spill_gb / shuffle_total_gb
            
            # Advisory: don't set — let EMR defaults handle (64MB + AQE coalesces as needed)
            # Setting advisory explicitly risks spill (1GB advisory caused 158TB spill on one replicated workload)
            # EMR's default AQE coalescing is safe and effective for all workload sizes
            
            # Partitions: if spill is significant relative to shuffle, compute from zero-spill formula.
            # Serverless sources only — EC2 sources are sized upstream by
            # _ec2_partition_budget from per-stage peak shuffle with a ≤2-wave cap.
            # This block previously also ran for EC2 sources using APP-LEVEL
            # cumulative shuffle, which overshoots by ~stage count (verified:
            # emitted 5250 partitions × 82 executors for a 253-stage job →
            # 4-5 waves/stage → shuffle-fetch congestion collapse, 75% of
            # executor time in fetch-wait, 301min vs 25min for the same job).
            if spill_ratio > 0.05 and not is_ec2:
                # Zero-spill target: peak_shuffle / (per_task_mem * 0.7)
                # Floor, never ceiling: the caller's sp may already be larger
                # (spill-aware sizing upstream); overwriting it here silently
                # reverted the 4000-partition fix for an 8.5T-spill window
                # sort back to 1000.
                peak_shuffle_gb = max(s_in_gb, s_out_gb)
                zero_spill_parts = int(peak_shuffle_gb / (per_task_mem_gb * 0.7))
                sp = max(sp, 1000, zero_spill_parts)
                # The fetch-bound ceiling wins over the zero-spill floor: on a
                # fetch-bound reduce, the run with more partitions (smaller
                # blocks) was the slower and costlier one despite less spill.
                if _fetch_ceiling is not None:
                    sp = min(sp, max(1000, _fetch_ceiling))
                cfg['spark.sql.shuffle.partitions'] = str(sp)
                # MaxExecutors: size for 2-3 waves (avoid 4-6 waves of waiting).
                # Waves are sized from SHUFFLE-based partitions only: partitions
                # added for sort-footprint (spill) make tasks smaller, not the
                # fleet bigger — coupling executors to spill-inflated sp turned
                # a 12-exec cost rec into 130 on a mostly-idle source.
                target_waves = 4
                needed_exec = int(max(1000, zero_spill_parts) / (worker_cfg["vcpu"] * target_waves))
                needed_exec = max(needed_exec, max_exec)  # don't reduce below existing
                if needed_exec > max_exec:
                    cfg['spark.dynamicAllocation.maxExecutors'] = str(needed_exec)
                    cfg['spark.dynamicAllocation.minExecutors'] = str(max(3, needed_exec // 3))
                    cfg['spark.dynamicAllocation.initialExecutors'] = str(max(3, needed_exec // 3))
            elif s_out_gb > 10 and is_ec2:
                # Don't set advisory — EMR defaults are safe for all workloads
                pass
            # Preserve AQE coalescing settings from source when set
            # Stability-first: don't override AQE skew/rebalance settings (let EMR defaults handle)
            # Only set parallelismFirst=false (proven safe, -24% runtime improvement)
            cfg['spark.sql.adaptive.coalescePartitions.parallelismFirst'] = 'false'
            cfg.update(_get_timeout_configs(i_in_gb, duration))
            cfg.update(_get_s3_retry_configs(i_in_gb, i_out_gb))
            cfg.update(_get_iceberg_configs())
            if sh_ratio > 30:
                cfg.update({"spark.shuffle.compress": "true", "spark.shuffle.spill.compress": "true"})

            # Serverless: recommend zstd when disk-bound with CPU headroom
            # zstd gives 50-100% better compression than lz4, reducing disk IO significantly
            if not is_ec2 and shuffle_fetch_wait_pct > 20 and cpu_pct < 50:
                cfg["spark.io.compression.codec"] = "zstd"
            # Fetch-bound: fetch more per round-trip. 96m is double Spark's 48m
            # default; it enlarges Netty direct buffers, which are charged to
            # memory overhead, so the increase is modest.
            if not is_ec2 and shuffle_fetch_wait_pct > FETCH_BOUND_WAIT_PCT:
                cfg["spark.reducer.maxSizeInFlight"] = "96m"
            cfg.update(DATA_PREFETCH_CONFS)
            # Append to any executor JVM options already in the cfg or the
            # source job (the extractor does not capture source JVM options).
            _jvm = cfg.get("spark.executor.extraJavaOptions", "")
            if EXECUTOR_JAVA_OPTION_THP not in _jvm:
                cfg["spark.executor.extraJavaOptions"] = f"{_jvm} {EXECUTOR_JAVA_OPTION_THP}".strip()
            # Huge map count from a scan: bigger input splits mean fewer map
            # tasks, and blocks = bytes / (maps x reducers) grow with them.
            if _huge_map_scan:
                _mpb = "1g" if _max_map_tasks >= 500_000 else "512m"
                if _size_to_bytes(cfg.get("spark.sql.files.maxPartitionBytes", "128m")) < _size_to_bytes(_mpb):
                    cfg["spark.sql.files.maxPartitionBytes"] = _mpb
            # Serverless storage: only when explicitly enabled and disk pressure is safe.
            # Eligibility is the service's hard limits, measured from failures:
            # cumulative shuffle written (not per stage - stages of 258 GB and
            # 1.26 TB ran cleanly on it) and map tasks per shuffle. Source
            # spill blocks it (serverless storage leaves a 20 GB local disk),
            # unless the spill came from too few partitions on a huge-map-count
            # job that is re-recommended with >=5x the partitions.
            if serverless_storage:
                disk_spill_per_exec = (disk_spill_gb + spill_gb) / max(max_exec, 1)
                _ss_spill_ok = (disk_spill_gb == 0 and disk_spill_per_exec <= 15) or _spill_from_partitions
                if _ss_spill_ok and _ss_within_limits:
                    cfg["spark.aws.serverlessStorage.enabled"] = "true"
                    # The deploy rejects ANY disk key with serverless storage,
                    # the driver's included, and these two shuffle settings.
                    for _k in ("spark.emr-serverless.executor.disk",
                               "spark.emr-serverless.executor.disk.type",
                               "spark.emr-serverless.driver.disk",
                               "spark.sql.adaptive.localShuffleReader.enabled",
                               "spark.shuffle.useOldFetchProtocol"):
                        cfg.pop(_k, None)

            # Driver-only tail: release executors that shuffle tracking would
            # hold through a long output commit. Local-disk shuffle only (with
            # serverless storage executors don't hold shuffle).
            _tail_timeout = _tail_shuffle_tracking_timeout(row.get('_task_activity_raw'))
            if _tail_timeout and cfg.get("spark.aws.serverlessStorage.enabled") != "true":
                cfg["spark.dynamicAllocation.shuffleTracking.timeout"] = f"{_tail_timeout}s"

            # Balanced DRA rate controls for ramp-wasteful queries (COST mode only).
            # Performance-optimized mode intentionally keeps an aggressive ramp (its goal
            # is minimum wall-clock), so throttling would be counterproductive there.
            _dur_min = duration * 60 if duration else 0
            _sh_ratio = (s_out_gb / i_in_gb) if i_in_gb > 0 else 0
            _sustained_shuffle = _sh_ratio > 0.5 and cpu_pct > 80
            _spill_bound = (spill_gb / max(s_in_gb + s_out_gb, 1)) > 0.05
            _ramp_wasteful = ((0 < _dur_min <= 10) or (idle_pct > 60)) and not _sustained_shuffle and not _spill_bound
            if cfg_mode == "cost" and _ramp_wasteful:
                cfg["spark.dynamicAllocation.executorAllocationRatio"] = "0.5"
                cfg["spark.dynamicAllocation.sustainedSchedulerBacklogTimeout"] = "15s"
                # Rate controls replace the hard ceiling (the validated Balanced DRA shape).
                # Keeping both re-introduces the ramp waste; drop the static cap.
                cfg.pop("spark.dynamicAllocation.maxExecutors", None)
            return cfg
        
        # Cost recommendation
        cost_rec = {
            "application_id": app_id,
            "application_name": name,
            "optimization_mode": "cost",
            "metrics": base_metrics,
        }
        if job_id:
            cost_rec["job_id"] = job_id
        cost_rec.update({
            "worker": {
                "type": worker_type,
                "vcpu": worker_cfg["vcpu"],
                "memory_gb": worker_cfg["memory"],
                "max_executors": max_exec_cost,
                "min_executors": min_exec_cost,
                "total_vcpu_capacity": max_exec_cost * worker_cfg["vcpu"],
                "total_memory_capacity": max_exec_cost * worker_cfg["memory"],
            },
            "spark_configs": build_spark_cfg(max_exec_cost, min_exec_cost, sp_cost, executor_disk_cost),
            "recommended_release": RECOMMENDED_RELEASE_LABEL,
            "recommended_release_note": RECOMMENDED_RELEASE_NOTE,
            "shuffle_tuned": {
                "partitions": sp_cost,
                "target_partition_size_mib": target_mib_cost,
                "auto_tuned": True,
            },
        })
        
        # Performance recommendation
        perf_rec = {
            "application_id": app_id,
            "application_name": name,
            "optimization_mode": "performance",
            "metrics": base_metrics,
        }
        if job_id:
            perf_rec["job_id"] = job_id
        perf_rec.update({
            "worker": {
                "type": worker_type,
                "vcpu": worker_cfg["vcpu"],
                "memory_gb": worker_cfg["memory"],
                "max_executors": max_exec_perf,
                "min_executors": min_exec_perf,
                "total_vcpu_capacity": max_exec_perf * worker_cfg["vcpu"],
                "total_memory_capacity": max_exec_perf * worker_cfg["memory"],
            },
            "spark_configs": build_spark_cfg(max_exec_perf, min_exec_perf, sp_perf, executor_disk_perf, cfg_mode="performance"),
            "recommended_release": RECOMMENDED_RELEASE_LABEL,
            "recommended_release_note": RECOMMENDED_RELEASE_NOTE,
            "shuffle_tuned": {
                "partitions": sp_perf,
                "target_partition_size_mib": target_mib_perf,
                "auto_tuned": True,
            },
        })
        
        # EC2 → Serverless: proactively exclude InferWindowGroupLimit.
        # The Spark 3.5.5+ codegen regression (broken WindowGroupLimit codegen
        # → interpreted fallback, 10-50x slower window stages) CANNOT be
        # detected from an EC2 source log — the source ran a Spark version
        # where the rule doesn't exist or isn't broken. Skew-based detection
        # only works for Serverless-source logs. Window functions are
        # identified from window-shaped stage signatures (few-task stages
        # with high skew are unreliable on EC2 logs, so gate only on source
        # platform: the exclusion is a no-op on queries without window
        # functions and removes a known crash-adjacent regression otherwise).
        _wgl_rule = 'org.apache.spark.sql.catalyst.optimizer.InferWindowGroupLimit'
        if is_ec2 and not (window_skew_findings or window_coalesce_regression):
            for _rec in (cost_rec, perf_rec):
                _existing = _rec['spark_configs'].get('spark.sql.optimizer.excludedRules', '')
                if _wgl_rule not in _existing:
                    _rec['spark_configs']['spark.sql.optimizer.excludedRules'] = (
                        f'{_existing},{_wgl_rule}' if _existing else _wgl_rule)
            _wgl_note = {
                'type': 'window_group_limit_proactive',
                'severity': 'MEDIUM',
                'message': ('EC2 source: InferWindowGroupLimit excluded proactively. '
                            'EMR Serverless Spark 3.5.5+ has a codegen regression in '
                            'WindowGroupLimitExec (interpreted fallback, 10-50x slower '
                            'window stages). The source event log cannot exhibit this '
                            'bug, so it is excluded preventively; no-op without window '
                            'functions.'),
                'recommendation': f'spark.sql.optimizer.excludedRules={_wgl_rule}',
                'affected_stages': [],
            }
            cost_rec.setdefault('bottleneck_warnings', []).append(_wgl_note)
            perf_rec.setdefault('bottleneck_warnings', []).append(_wgl_note)

        # Inject WindowGroupLimit recommendation if detected
        if window_skew_findings or window_coalesce_regression:
            excluded_rule = 'org.apache.spark.sql.catalyst.optimizer.InferWindowGroupLimit'
            wgl_type = 'window_group_limit_skew' if window_skew_findings else 'window_group_limit_coalesce_regression'
            wgl_msg = (f'Stage(s) with extreme skew from InferWindowGroupLimit optimizer rule. '
                       f'{len(window_skew_findings)} stage(s) affected, '
                       f'worst: stage {window_skew_findings[0]["stage_id"]} '
                       f'({window_skew_findings[0]["pct_of_job"]}% of job time, '
                       f'{window_skew_findings[0]["skew_ratio"]}x skew ratio).') if window_skew_findings else (
                       'InferWindowGroupLimit causing AQE coalescing imbalance with window functions. '
                       'Small coalesced stages near failed shuffle stages indicate uneven partition distributions.')
            cost_rec['bottleneck_warnings'] = [{
                'type': wgl_type,
                'severity': 'HIGH',
                'message': wgl_msg,
                'recommendation': f'spark.sql.optimizer.excludedRules={excluded_rule}',
                'affected_stages': window_skew_findings if window_skew_findings else [],
            }]
            perf_rec['bottleneck_warnings'] = cost_rec['bottleneck_warnings']
            # Add to spark_configs
            existing = cost_rec['spark_configs'].get('spark.sql.optimizer.excludedRules', '')
            rules = f'{existing},{excluded_rule}' if existing else excluded_rule
            cost_rec['spark_configs']['spark.sql.optimizer.excludedRules'] = rules
            perf_rec['spark_configs']['spark.sql.optimizer.excludedRules'] = rules

        for _rec in (cost_rec, perf_rec):
            _clamp_note = _clamp_to_application_capacity(_rec, application_max_vcpu)
            if _clamp_note and not any(n['type'] == _clamp_note['type'] for n in _rule_notes):
                _rule_notes.append(_clamp_note)
            if fast_start:
                _fs_note = _apply_fast_start(_rec)
                if not any(n['type'] == 'fast_start' for n in _rule_notes):
                    _rule_notes.append(_fs_note)
        if _cut_cost or _cut_perf:
            _rule_notes.append({
                'type': 'executors_bounded_by_task_demand',
                'severity': 'LOW',
                'message': (f'maxExecutors was lowered to match the most tasks that can run at once '
                            f'({_peak_task_demand(stages_raw)} tasks, from the stage DAG). Cores beyond that never '
                            'run a task but dynamic allocation still allocates and bills them.'),
                'recommendation': 'spark.dynamicAllocation.maxExecutors',
                'affected_stages': [],
            })
        _load_note = _serving_load_note(worker_cfg, cost_rec['worker']['max_executors'], s_out_gb,
                                        orig_cores, _proven_shape) if not is_ec2 else None
        if _load_note:
            _rule_notes.append(_load_note)
        _peak_vcpu = max(cost_rec['worker']['max_executors'], perf_rec['worker']['max_executors']) * worker_cfg['vcpu']
        _cap_note = _capacity_review_note(_peak_vcpu, worker_cfg['vcpu'])
        if _cap_note:
            _rule_notes.append(_cap_note)
        _ex_cfg, _ex_note = _exclude_on_failure(row.get('_failure_summary'))
        if _ex_note:
            cost_rec['spark_configs'].update(_ex_cfg)
            perf_rec['spark_configs'].update(_ex_cfg)
            _rule_notes.append(_ex_note)
        _rule_notes.extend(_spill_diagnosis(stages_raw, worker_cfg))
        if _huge_map_scan and 'spark.sql.files.maxPartitionBytes' in cost_rec['spark_configs']:
            _rule_notes.append({
                'type': 'huge_map_count_bigger_input_splits',
                'severity': 'MEDIUM',
                'message': (f'The {_max_map_tasks}-task scan is the huge map stage. '
                            f'spark.sql.files.maxPartitionBytes={cost_rec["spark_configs"]["spark.sql.files.maxPartitionBytes"]} '
                            '(default 128m) cuts its map tasks roughly in proportion and so grows the shuffle blocks. '
                            'It does not change the count when the scan reads files smaller than the split size '
                            '(compact small files at the source).'),
                'recommendation': f'spark.sql.files.maxPartitionBytes={cost_rec["spark_configs"]["spark.sql.files.maxPartitionBytes"]}',
                'affected_stages': [],
            })

        _rule_notes.append({
            'type': 'data_prefetch_and_huge_pages',
            'severity': 'LOW',
            'message': ('Added spark.sql.dataprefetch.* (file-scan prefetch with parallel chunk downloads, instance '
                        'type check off) and -XX:+UseTransparentHugePages on executors. If the job already sets '
                        'spark.executor.extraJavaOptions, merge this flag into it instead of replacing the value.'),
            'recommendation': 'spark.sql.dataprefetch.enabled=true',
            'affected_stages': [],
        })

        if serverless_storage and _ss_blocked and not _huge_map_small_blocks:
            _rule_notes.append({
                'type': 'serverless_storage_not_eligible',
                'severity': 'MEDIUM',
                'message': 'Serverless storage was requested but this job cannot use it: ' + '; '.join(_ss_blocked) + '.',
                'recommendation': 'keep local disk (do not set spark.aws.serverlessStorage.enabled)',
                'affected_stages': [],
            })
        if (cost_rec['spark_configs'].get('spark.aws.serverlessStorage.enabled') == 'true'
                or perf_rec['spark_configs'].get('spark.aws.serverlessStorage.enabled') == 'true'):
            _rule_notes.append({
                'type': 'serverless_storage_bypasses_initial_capacity',
                'severity': 'LOW',
                'message': ('A job with serverless storage always provisions on-demand workers and leaves '
                            'pre-initialized capacity unused, while that capacity keeps billing.'),
                'recommendation': ('If the application has initialCapacity, remove it or keep this job on '
                                   'local disk (no spark.aws.serverlessStorage.enabled).'),
                'affected_stages': [],
            })
        if 'spark.reducer.maxSizeInFlight' in cost_rec['spark_configs']:
            _rule_notes.append({
                'type': 'fetch_batching_raised',
                'severity': 'LOW',
                'message': (f'Shuffle fetch wait is {shuffle_fetch_wait_pct:.0f}% of run time (> {FETCH_BOUND_WAIT_PCT}%). '
                            'spark.reducer.maxSizeInFlight=96m (default 48m) batches more data per fetch round-trip. '
                            'It enlarges Netty direct buffers, which count toward memory overhead, so if executors '
                            'show off-heap or overhead OOMs, raise spark.executor.memoryOverhead.'),
                'recommendation': 'spark.reducer.maxSizeInFlight=96m',
                'affected_stages': [],
            })

        if _rule_notes:
            cost_rec.setdefault('bottleneck_warnings', []).extend(_rule_notes)
            # The WindowGroupLimit path above can share one list between modes
            if perf_rec.get('bottleneck_warnings') is not cost_rec['bottleneck_warnings']:
                perf_rec.setdefault('bottleneck_warnings', []).extend(_rule_notes)

        cost_recs.append(cost_rec)
        perf_recs.append(perf_rec)

        # IO-optimized: only for shuffle I/O bound jobs (>50% time in fetch wait)
        DOWNSIZE_MAP = {
            # (current_type, multiplier) -> target_type
            ("Large", 2): "Medium",
            ("Large", 4): "Small",
            ("Medium", 2): "Small",
        }
        WORKER_RANGES_IO = {
            "Small":  {"vcpu": 4,  "min_mem": 8,  "max_mem": 27, "mem_step": 1},
            "Medium": {"vcpu": 8,  "min_mem": 16, "max_mem": 54, "mem_step": 4},
            "Large":  {"vcpu": 16, "min_mem": 64, "max_mem": 108, "mem_step": 8},
        }
        io_mult = 0
        io_target = None
        if shuffle_fetch_wait_pct > 50 and spill_gb < 20000:
            # IOPS-based: 5 MB/s effective per disk for shuffle random IO
            # Target: shuffle IO completes within 30% of job duration
            # Skip when spill > 20TB — high spill + fetch wait indicates capacity/OOM issue,
            # not disk throughput. Downsizing would make OOM worse.
            dur_sec = duration * 3600
            total_shuf_mb = (s_in_gb + s_out_gb) * 1024
            target_sec = dur_sec * 0.3
            if target_sec > 0:
                disks_needed = int(total_shuf_mb / (5 * target_sec) + 0.5)
            else:
                disks_needed = max_exec_cost
            # Cap multiplier based on worker count: more workers = more N^2
            # network overhead, so prefer fewer larger workers
            max_allowed = 2 if max_exec_cost > 200 else 4
            io_exec_target = max(max_exec_cost, min(max_exec_cost * max_allowed, disks_needed))
            io_mult = max(1, round(io_exec_target / max_exec_cost)) if max_exec_cost > 0 else 0
            io_mult = min(io_mult, max_allowed)
            io_target = DOWNSIZE_MAP.get((worker_type, io_mult))
            if not io_target and io_mult > 2:
                io_target = DOWNSIZE_MAP.get((worker_type, 4)) or DOWNSIZE_MAP.get((worker_type, 2))
                io_mult = 4 if DOWNSIZE_MAP.get((worker_type, 4)) else 2
            elif not io_target and io_mult > 1:
                io_target = DOWNSIZE_MAP.get((worker_type, 2))
                io_mult = 2
        if io_mult and io_target:
            io_type = io_target
            io_r = WORKER_RANGES_IO[io_type]
            # Keep same per-task memory: original_mem / original_vcpu * new_vcpu
            per_task_mem = worker_cfg["memory"] / worker_cfg["vcpu"]
            io_mem = int(per_task_mem * io_r["vcpu"])
            io_mem = min(io_r["max_mem"], max(io_r["min_mem"],
                         io_r["min_mem"] + (-(-(io_mem - io_r["min_mem"]) // io_r["mem_step"])) * io_r["mem_step"]))
            io_max = max_exec_cost * io_mult
            io_min = min_exec_cost * io_mult
            io_disk = _calculate_executor_disk(
                s_out_gb, _eff_disk_spill, io_max,
                worker_vcpu=io_r["vcpu"],
                stages=stages_raw, fetch_wait_pct=shuffle_fetch_wait_pct)
            io_cfg = {"vcpu": io_r["vcpu"], "memory": io_mem}
            # Temporarily swap worker_cfg for build_spark_cfg
            saved_cfg, saved_type = worker_cfg, worker_type
            worker_cfg, worker_type = io_cfg, io_type
            io_rec = {
                "application_id": app_id,
                "application_name": name,
                "optimization_mode": "io_optimized",
                "metrics": base_metrics,
            }
            if job_id:
                io_rec["job_id"] = job_id
            io_rec.update({
                "worker": {
                    "type": io_type,
                    "vcpu": io_r["vcpu"],
                    "memory_gb": io_mem,
                    "max_executors": io_max,
                    "min_executors": io_min,
                    "total_vcpu_capacity": io_max * io_r["vcpu"],
                    "total_memory_capacity": io_max * io_mem,
                },
                "spark_configs": build_spark_cfg(io_max, io_min, sp_cost, io_disk),
                "shuffle_tuned": {
                    "partitions": sp_cost,
                    "target_partition_size_mib": target_mib_cost,
                    "auto_tuned": True,
                },
            })
            worker_cfg, worker_type = saved_cfg, saved_type
            # For IO-bound jobs, the IO config IS the cost-efficient config
            saved_warnings = cost_recs[-1].get('bottleneck_warnings')
            cost_recs[-1] = dict(io_rec)
            cost_recs[-1]["optimization_mode"] = "cost"
            if saved_warnings:
                cost_recs[-1]['bottleneck_warnings'] = saved_warnings
                # Re-apply only the excludedRules fix; other warnings are notes
                excluded = next((w.get('recommendation', '') for w in saved_warnings
                                 if (w.get('recommendation') or '').startswith('spark.sql.optimizer.excludedRules=')), '')
                if excluded:
                    cost_recs[-1]['spark_configs'][excluded.split('=')[0]] = excluded.split('=', 1)[1]
            # Perf mode: keep large workers if they already have enough disks.
            # Otherwise, find the smallest worker type that meets the disk target
            # while preserving total core count — smaller workers are cheaper.
            if max_exec_perf < io_max:
                perf_orig_cores = max_exec_perf * worker_cfg["vcpu"]
                best = None
                for try_type in ["Small", "Medium", "Large"]:
                    tr = WORKER_RANGES_IO[try_type]
                    need_exec = io_max  # must match cost disk count
                    total_cores = need_exec * tr["vcpu"]
                    if total_cores >= perf_orig_cores:
                        per_task_mem = worker_cfg["memory"] / worker_cfg["vcpu"]
                        tmem = int(per_task_mem * tr["vcpu"])
                        tmem = max(tr["min_mem"], min(tr["max_mem"], tmem))
                        tmem = tmem - (tmem - tr["min_mem"]) % tr["mem_step"] if tmem < tr["max_mem"] else tr["max_mem"]
                        best = (try_type, tr, need_exec, tmem)
                        break
                if best:
                    btype, br, bexec, bmem = best
                    bmin = max(1, bexec // 2)
                    perf_recs[-1]["worker"] = {
                        "type": btype, "vcpu": br["vcpu"], "memory_gb": bmem,
                        "max_executors": bexec, "min_executors": bmin,
                        "total_vcpu_capacity": bexec * br["vcpu"],
                        "total_memory_capacity": bexec * bmem,
                    }
                    perf_recs[-1]["spark_configs"] = build_spark_cfg(
                        bexec, bmin, sp_perf, executor_disk_perf,
                        vcpu_override=br["vcpu"], mem_override=bmem, cfg_mode="performance")
                else:
                    # Fallback: inflate original workers to match disk count
                    max_exec_perf = io_max
                    min_exec_perf = max(1, max_exec_perf // 2)
                    perf_recs[-1]["worker"]["max_executors"] = max_exec_perf
                    perf_recs[-1]["worker"]["min_executors"] = min_exec_perf
                    perf_recs[-1]["worker"]["total_vcpu_capacity"] = max_exec_perf * worker_cfg["vcpu"]
                    perf_recs[-1]["worker"]["total_memory_capacity"] = max_exec_perf * worker_cfg["memory"]
                    perf_recs[-1]["spark_configs"] = build_spark_cfg(max_exec_perf, min_exec_perf, sp_perf, executor_disk_perf, cfg_mode="performance")
        # No IO rec for non-IO-bound jobs or already-Small workers
    
    # Process applications with no input data - recommend minimal config
    for _, row in df_no_data.iterrows():
        app_id = row.get('application_id', 'N/A')
        name = row.get('application_name', 'N/A')
        
        max_exec_minimal = 2
        min_exec_minimal = 1
        
        minimal_rec = {
            "application_id": app_id,
            "application_name": name,
            "optimization_mode": "minimal",
            "note": "No input data detected - minimal configuration recommended",
            "metrics": {
                "input_gb": 0.0,
                "duration_hours": 0.0,
            },
            "worker": {
                "type": "Small",
                "vcpu": 1,
                "memory_gb": 2,
                "max_executors": max_exec_minimal,
                "min_executors": min_exec_minimal,
                "total_vcpu_capacity": 2,
                "total_memory_capacity": 4
            },
            "spark_configs": {
                "spark.driver.cores": "1",
                "spark.driver.memory": "2G",
                "spark.executor.cores": "1",
                "spark.executor.memory": "2g",
                "spark.executor.instances": str(max_exec_minimal),
                "spark.dynamicAllocation.enabled": "true",
                "spark.dynamicAllocation.maxExecutors": str(max_exec_minimal),
                "spark.dynamicAllocation.minExecutors": str(min_exec_minimal),
                "spark.dynamicAllocation.initialExecutors": str(min_exec_minimal),
                "spark.hadoop.fs.s3a.connection.ssl.enabled": "true",
                "spark.sql.catalog.spark_catalog": "org.apache.iceberg.spark.SparkSessionCatalog",
                "spark.sql.catalog.spark_catalog.type": "hive",
                "spark.sql.extensions": "org.apache.iceberg.spark.extensions.IcebergSparkSessionExtensions",
            }
        }
        
        cost_recs.append(minimal_rec)
        perf_recs.append(minimal_rec)
    
    # The worker section and the dynamicAllocation confs are two views of one
    # decision — build_spark_cfg may raise the confs after the worker section
    # is frozen (zero-spill executor bump), which shipped contradictory
    # recommendations (worker.max_executors=12 vs conf 15). The confs are what
    # the job actually runs with, so they win.
    for _recs in (cost_recs, perf_recs):
        for _r in _recs:
            _w, _c = _r.get("worker"), _r.get("spark_configs", {})
            if not _w:
                continue
            _cmax = int(_c.get("spark.dynamicAllocation.maxExecutors", 0) or 0)
            _cmin = int(_c.get("spark.dynamicAllocation.minExecutors", 0) or 0)
            if _cmax and _cmax != _w["max_executors"]:
                _w["max_executors"] = _cmax
                _w["total_vcpu_capacity"] = _cmax * _w["vcpu"]
                _w["total_memory_capacity"] = _cmax * _w["memory_gb"]
            if _cmin and _cmin != _w["min_executors"]:
                _w["min_executors"] = _cmin

    log.info("Generated %d cost, %d performance recommendations",
             len(cost_recs), len(perf_recs))
    return cost_recs, perf_recs


if __name__ == "__main__":
    import argparse
    
    parser = argparse.ArgumentParser(description="Dual-mode EMR Serverless recommender (S3 or Local)")
    parser.add_argument("--input-path", required=True, help="S3 path (s3://bucket/prefix) or local path")
    parser.add_argument("--region", default="us-east-1", help="AWS region (for S3 only)")
    parser.add_argument("--limit", type=int, default=100, help="Max applications")
    parser.add_argument("--target-partition-size", type=int, default=1024,
                        help="Target shuffle partition size in MiB (default: 1024 = 1GB)")
    parser.add_argument("--output-cost", default="recommendations_cost_optimized.json", help="Cost output file")
    parser.add_argument("--output-perf", default="recommendations_performance_optimized.json", help="Performance output file")
    parser.add_argument("--format-job-config", action="store_true",
                        help="Format output to job configuration format")
    parser.add_argument("--cost-optimized", action="store_true",
                        help="Generate only cost-optimized recommendations")
    parser.add_argument("--performance-optimized", action="store_true",
                        help="Generate only performance-optimized recommendations")
    parser.add_argument("--individual-files", action="store_true",
                        help="Generate individual JSON files per job (1-jobname.json, 2-jobname.json, ...)")
    parser.add_argument("--serverless-storage", action="store_true",
                        help="Enable serverless storage recommendations (disabled by default)")
    parser.add_argument("--application-max-vcpu", type=int, default=0,
                        help="Application maximumCapacity in vCPU; maxExecutors is limited to what it admits")
    parser.add_argument("--fast-start", action="store_true",
                        help="Opt in: start with up to 128 vCPU of workers and begin at 25%% registered or 10 s")
    parser.add_argument("--write-to-iceberg-table",
                        help="Write recommendations to Iceberg table (catalog.database.table)")
    
    args = parser.parse_args()
    
    # Generate recommendations
    cost_recs, perf_recs = generate_dual_recommendations(
        args.input_path,
        args.limit,
        args.target_partition_size,
        serverless_storage=args.serverless_storage,
        application_max_vcpu=args.application_max_vcpu,
        fast_start=args.fast_start
    )
    
    # Determine which recommendations to generate
    generate_cost = not args.performance_optimized  # Generate cost unless perf-only
    generate_perf = not args.cost_optimized  # Generate perf unless cost-only
    
    # Write recommendations
    if generate_cost:
        if args.format_job_config:
            from format_to_job_config import format_to_job_config
            cost_jobs = [format_to_job_config(rec) for rec in cost_recs]
            
            if args.individual_files:
                # Write individual files
                output_dir = Path(args.output_cost).parent
                output_dir.mkdir(parents=True, exist_ok=True)
                for i, job in enumerate(cost_jobs, 1):
                    job_name = job.get('job_name', f'job_{i}').replace(' ', '_').replace('-job', '')
                    filename = output_dir / f"{i}-{job_name}.json"
                    filename.write_text(json.dumps(job, indent=2))
                log.info("Cost-optimized job configs written to %d individual files in %s", len(cost_jobs), output_dir)
            else:
                # Write single file
                cost_job_file = args.output_cost.replace('.json', '_job_config.json')
                Path(cost_job_file).parent.mkdir(parents=True, exist_ok=True)
                Path(cost_job_file).write_text(json.dumps(cost_jobs, indent=2))
                log.info("Cost-optimized job config written to %s", cost_job_file)
        else:
            Path(args.output_cost).write_text(json.dumps(cost_recs, indent=2))
            log.info("Cost-optimized recommendations written to %s", args.output_cost)
    
    if generate_perf:
        if args.format_job_config:
            from format_to_job_config import format_to_job_config
            perf_jobs = [format_to_job_config(rec) for rec in perf_recs]
            
            if args.individual_files:
                # Write individual files
                output_dir = Path(args.output_perf).parent
                output_dir.mkdir(parents=True, exist_ok=True)
                for i, job in enumerate(perf_jobs, 1):
                    job_name = job.get('job_name', f'job_{i}').replace(' ', '_').replace('-job', '')
                    filename = output_dir / f"{i}-{job_name}.json"
                    filename.write_text(json.dumps(job, indent=2))
                log.info("Performance-optimized job configs written to %d individual files", len(perf_jobs))
            else:
                # Write single file
                perf_job_file = args.output_perf.replace('.json', '_job_config.json')
                Path(perf_job_file).parent.mkdir(parents=True, exist_ok=True)
                Path(perf_job_file).write_text(json.dumps(perf_jobs, indent=2))
                log.info("Performance-optimized job config written to %s", perf_job_file)
        else:
            Path(args.output_perf).write_text(json.dumps(perf_recs, indent=2))
            log.info("Performance-optimized recommendations written to %s", args.output_perf)

    # Write to Iceberg table if requested
    if args.write_to_iceberg_table:
        from write_to_iceberg import write_to_iceberg
        recs_to_write = []
        if generate_cost:
            recs_to_write.extend(cost_recs)
        if generate_perf:
            recs_to_write.extend(perf_recs)
        write_to_iceberg(recs_to_write, args.write_to_iceberg_table, args.region)
    
    # Print comparison (only if both modes generated)
    if generate_cost and generate_perf:
        print("\n" + "="*80)
        print("COMPARISON SUMMARY")
        print("="*80)
    print(f"{'App Name':<40} | {'Mode':<11} | {'Max Exec':>8} | {'Total vCPU':>10}")
    print("-"*80)
    for cost, perf in zip(cost_recs[:10], perf_recs[:10]):
        name = cost['application_name'][:38]
        print(f"{name:<40} | {'Cost':<11} | {cost['worker']['max_executors']:>8} | {cost['worker']['total_vcpu_capacity']:>10}")
        print(f"{'':<40} | {'Performance':<11} | {perf['worker']['max_executors']:>8} | {perf['worker']['total_vcpu_capacity']:>10}")
        diff_exec = perf['worker']['max_executors'] - cost['worker']['max_executors']
        diff_pct = (diff_exec / cost['worker']['max_executors'] * 100) if cost['worker']['max_executors'] > 0 else 0
        print(f"{'':<40} | {'Difference':<11} | {diff_exec:>+8} | {diff_pct:>+9.1f}%")
        print("-"*80)
