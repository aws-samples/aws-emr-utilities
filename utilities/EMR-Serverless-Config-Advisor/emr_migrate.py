#!/usr/bin/env python3
"""
EMR on EC2 -> EMR Serverless migration assistant
================================================

Moves Spark workloads from an EMR on EC2 cluster to EMR Serverless in four
steps. Nothing in the source cluster is changed at any step.

  assess     Classify a cluster and each of its steps as READY,
             NEEDS_ATTENTION or NOT_READY, with the reasons.
  translate  Turn the cluster and its steps into an EMR Serverless
             application definition and one StartJobRun request per step,
             plus a review report that lists every Spark property as
             carried over, translated, needs your decision, or dropped
             (always with the reason).
  fleet      Run `assess` over many clusters and summarise readiness and the
             most common blockers.
  validate   Static checks on a translated plan (always), and an optional
             watched trial run that compares the Serverless run with the EC2
             baseline. `--revert` deletes only what the trial created.

Inputs work offline or live:
  * offline: a JSON file with the outputs of `aws emr describe-cluster`,
    `list-steps`, `list-bootstrap-actions` and `list-instance-groups` (or
    `list-instance-fleets`), merged under those keys (see `load_cluster`).
  * live:    `--cluster-id j-XXXX` reads the same data with boto3 (read-only
    calls only).

Sizing: when Spark event logs from the EC2 runs are available
(`--event-log-recommendations`, the Fine Tuner's cost output), the measured
worker shape, executor counts and partitions replace the static translation
for those keys, and the review report records which source won.

Usage:
  python3 emr_migrate.py assess    --cluster-file cluster.json
  python3 emr_migrate.py translate --cluster-id j-ABC123 --output-dir plan/
  python3 emr_migrate.py fleet     --cluster-dir dumps/ --output fleet.md
  python3 emr_migrate.py validate  --plan-dir plan/
  python3 emr_migrate.py validate  --plan-dir plan/ --trial --application-role arn:... \
                                   --output-prefix-map s3://prod/=s3://scratch/trial/
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

# ---------------------------------------------------------------------------
# Platform facts (EMR Serverless). Kept in one place so they are easy to
# review and update when the service changes.
# ---------------------------------------------------------------------------

RECOMMENDED_RELEASE = "emr-7.14.0"
MIN_SERVERLESS_RELEASE = (6, 6)          # first EMR Serverless release line
# Worker vCPU -> (min, max) memory in GB that a worker of that size may have.
WORKER_MEMORY_GB = {1: (2, 8), 2: (4, 16), 4: (8, 30), 8: (16, 60), 16: (32, 120)}
MEMORY_OVERHEAD_FACTOR = 0.10            # Spark default executor overhead
DISK_GB = {"standard": (20, 200), "shuffle_optimized": (20, 2000)}

READY, ATTENTION, NOT_READY = "READY", "NEEDS_ATTENTION", "NOT_READY"
_RANK = {READY: 0, ATTENTION: 1, NOT_READY: 2}

# Applications EMR Serverless can run jobs for.
SERVERLESS_APPS = {"spark", "hive"}
# Applications that are only infrastructure for Spark on YARN and need no port.
HARMLESS_APPS = {"hadoop", "livy", "zeppelin", "jupyterhub", "jupyterenterprisegateway",
                 "hcatalog", "tez", "ganglia", "hue", "zookeeper"}

# ---------------------------------------------------------------------------
# Spark property rules
#
# Each rule returns (action, new_key, new_value, reason). Actions:
#   carry      keep as is
#   translate  replace with the Serverless equivalent
#   decide     keep it out of the plan and ask the user (never silently drop
#              something that may matter at runtime, such as a listener)
#   drop       platform-managed or meaningless on Serverless (reason given)
# ---------------------------------------------------------------------------

CARRY, TRANSLATE, DECIDE, DROP = "carry", "translate", "decide", "drop"

# Rejected or managed by EMR Serverless: setting them fails the job or has
# no effect.
_MANAGED_EXACT = {
    "spark.master": "EMR Serverless sets the cluster manager",
    "spark.submit.deployMode": "EMR Serverless always runs the driver in the service",
    "spark.driver.host": "set by the service",
    "spark.driver.port": "set by the service",
    "spark.driver.bindAddress": "set by the service",
    "spark.blockManager.port": "set by the service",
    "spark.ui.port": "the Spark UI is served by the service",
    "spark.eventLog.dir": "event logs are managed by the service (StartJobRun rejects this key)",
    "spark.eventLog.enabled": "event logs are managed by the service",
    "spark.history.fs.logDirectory": "no history server to configure",
    "spark.shuffle.service.enabled": "there is no external shuffle service; shuffle tracking is used instead",
    "spark.shuffle.service.port": "there is no external shuffle service",
    "spark.local.dir": "scratch disk is set with spark.emr-serverless.executor.disk",
    "spark.decommission.enabled": "worker lifecycle is managed by the service",
    "spark.storage.decommission.enabled": "worker lifecycle is managed by the service",
    "spark.emr.default.executor.cores": "EC2 maximizeResourceAllocation default",
    "spark.emr.default.executor.memory": "EC2 maximizeResourceAllocation default",
    "spark.emr_cluster_id": "EC2 cluster identity",
    "spark.app.id": "set per run",
    "spark.app.startTime": "set per run",
    "spark.app.submitTime": "set per run",
    "spark.executorEnv.PYTHONPATH": "EMR Serverless sets the Python path for its runtime",
}
_MANAGED_PREFIX = {
    "spark.yarn.": "YARN-only setting",
    "spark.hadoop.yarn.": "YARN-only setting",
    "spark.shuffle.push.": "push-based shuffle needs an external shuffle service, which Serverless does not have",
    "spark.org.apache.hadoop.yarn.": "YARN web proxy setting",
    "spark.history.": "no history server to configure",
    "spark.hadoop.fs.s3.consistent": "EMRFS consistent view is obsolete (S3 is strongly consistent)",
    "spark.blacklist.": "renamed to spark.excludeOnFailure.* in Spark 3.1",
}

_RENAMES = {
    "spark.blacklist.enabled": "spark.excludeOnFailure.enabled",
}

_PATH_KEYS = ("spark.jars", "spark.files", "spark.archives", "spark.submit.pyFiles",
              "spark.sql.warehouse.dir", "spark.driver.extraClassPath",
              "spark.executor.extraClassPath", "spark.driver.extraLibraryPath",
              "spark.executor.extraLibraryPath", "spark.sql.hive.metastore.jars")

_EMR_INSTALL_DIRS = ("/usr/lib/", "/usr/share/aws/", "/docker/usr/", "/etc/hadoop/", "/etc/spark/")


def _is_remote_ok(entry: str) -> bool:
    """True for locations every Serverless worker can read (S3, Maven coordinates, http)."""
    return bool(re.match(r"^(s3a?|s3n|https?)://", entry)) or (":" in entry and "/" not in entry)


def _classify_paths(key: str, value: str) -> Optional[Tuple[str, str]]:
    """(action, reason) for path-bearing keys, or None to fall through."""
    if key not in _PATH_KEYS:
        return None
    if key.endswith(("ClassPath", "LibraryPath")):
        entries = [e for e in value.split(":") if e]
        if entries and all(e.startswith(_EMR_INSTALL_DIRS) for e in entries):
            return DROP, "points at EC2 install paths; EMR Serverless provides its own classpath"
        return DECIDE, ("custom local paths do not exist on Serverless workers; ship the files with "
                        "spark.jars/--archives from S3 or build a custom image")
    entries = [e for e in re.split(r"[,\s]+", value) if e]
    bad = [e for e in entries if not _is_remote_ok(e)]
    if not bad:
        return None
    if len(bad) == len(entries):
        return DECIDE, "HDFS or local paths are not reachable from Serverless; copy them to S3 and update the value"
    return DECIDE, f"mixes S3 and HDFS/local paths ({', '.join(bad[:3])}); move those entries to S3"


def classify_conf(key: str, value: str, context: Optional[dict] = None) -> Tuple[str, str, str, str]:
    """Classify one Spark property. Returns (action, new_key, new_value, reason)."""
    value = "" if value is None else str(value)
    ctx = context or {}
    if key in _RENAMES:
        return TRANSLATE, _RENAMES[key], value, f"renamed in Spark 3.1+ ({key} -> {_RENAMES[key]})"
    if key in _MANAGED_EXACT:
        return DROP, key, value, _MANAGED_EXACT[key]
    for prefix, reason in _MANAGED_PREFIX.items():
        if key.startswith(prefix):
            return DROP, key, value, reason
    path = _classify_paths(key, value)
    if path:
        return path[0], key, value, path[1]
    if key == "spark.extraListeners" or key == "spark.sql.queryExecutionListeners":
        return DECIDE, key, value, ("listener classes must be on the Serverless classpath; keep it only if "
                                    "its jar is shipped with the job, or monitoring that depends on it breaks")
    if key.startswith(("spark.kerberos.", "spark.hadoop.hadoop.security.authentication")) or \
            (key.endswith("security.authentication") and value.lower() == "kerberos"):
        return DECIDE, key, value, "Kerberos is not available on EMR Serverless; use IAM-based access instead"
    if key == "spark.hadoop.hive.metastore.uris" or key == "spark.hive.metastore.uris":
        return DECIDE, key, value, ("a Thrift Hive metastore needs networkConfiguration (VPC subnets and "
                                    "security groups) on the application, or a move to the AWS Glue Data Catalog")
    if key == "spark.hadoop.fs.defaultFS" and not value.startswith("s3"):
        return DROP, key, value, "there is no HDFS on Serverless; use fully qualified s3:// paths"
    if key == "spark.pyspark.python" or key == "spark.pyspark.driver.python":
        if value.startswith(("/usr/bin/python", "python")):
            return DROP, key, value, "EMR Serverless provides the Python runtime"
        return DECIDE, key, value, ("a custom Python environment must be packaged (--archives with a venv "
                                    "on S3, or a custom image)")
    if key == "spark.executor.instances":
        n = _int(value)
        src_cores = _int(ctx.get("executor_cores")) or 4
        new_cores = _fit_cores(src_cores)
        scaled = max(1, -(-n * src_cores // new_cores)) if n else 0
        note = f" ({n} x {src_cores} cores rescaled to {new_cores}-core workers)" if scaled != n else ""
        if ctx.get("dynamic_allocation", True):
            if not n:
                return DROP, key, value, "dynamic allocation is on and no executor count was given"
            return TRANSLATE, "spark.dynamicAllocation.initialExecutors", str(scaled), (
                "with dynamic allocation on, Spark uses spark.executor.instances as the starting executor "
                f"count{note}; the application maximumCapacity bounds growth")
        if scaled != n:
            return TRANSLATE, key, str(scaled), f"keeps the same total cores{note}"
        return CARRY, key, value, "dynamic allocation is off; fixed executor count kept"
    if key in ("spark.executor.cores", "spark.driver.cores"):
        cores = _int(value)
        fitted = _fit_cores(cores)
        if fitted != cores:
            return TRANSLATE, key, str(fitted), (f"{cores} cores is not a Serverless worker size; nearest "
                                                 f"supported size is {fitted}")
        return CARRY, key, value, "valid worker size"
    if key in ("spark.executor.memory", "spark.driver.memory"):
        role = "executor" if "executor" in key else "driver"
        cores = _int(ctx.get(f"{role}_cores")) or 4
        overhead = ctx.get(f"{role}_overhead_gb")
        fitted, why = _fit_memory(_mem_gb(value), _fit_cores(cores), overhead)
        if why:
            return TRANSLATE, key, f"{fitted}g", why
        return CARRY, key, value, "fits the worker memory range"
    return CARRY, key, value, "applies unchanged on Serverless"


def _int(v, default=0) -> int:
    try:
        return int(float(str(v).strip()))
    except (TypeError, ValueError):
        return default


def _mem_gb(v) -> float:
    s = str(v or "").strip().lower()
    m = re.match(r"^([\d.]+)\s*([kmgt]?)b?$", s)
    if not m:
        return 0.0
    n, unit = float(m.group(1)), m.group(2)
    return n / (1024 ** 2) if unit == "k" else n / 1024 if unit == "m" else n * 1024 if unit == "t" else n


def _fit_cores(cores: int) -> int:
    """Smallest supported worker vCPU that is >= cores, capped at 16."""
    for size in sorted(WORKER_MEMORY_GB):
        if cores <= size:
            return size
    return 16


def _fit_memory(memory_gb: float, cores: int, overhead_gb: Optional[float] = None) -> Tuple[int, str]:
    """Fit heap so heap + overhead sits inside the worker's memory range.

    Returns (heap_gb, reason) with an empty reason when no change is needed.
    """
    lo, hi = WORKER_MEMORY_GB[cores]
    if memory_gb <= 0:
        return int(hi / (1 + MEMORY_OVERHEAD_FACTOR)), f"no memory set; using the {cores} vCPU worker maximum"
    over = overhead_gb if overhead_gb else max(0.384, memory_gb * MEMORY_OVERHEAD_FACTOR)
    total = memory_gb + over
    if total > hi:
        heap = int((hi - over) if overhead_gb else hi / (1 + MEMORY_OVERHEAD_FACTOR))
        return heap, (f"{memory_gb:g} GB heap + {over:.1f} GB overhead exceeds the {hi} GB maximum of a "
                      f"{cores} vCPU worker; heap lowered to {heap} GB")
    if total < lo:
        heap = int(lo / (1 + MEMORY_OVERHEAD_FACTOR) + 0.999)
        return heap, f"below the {lo} GB minimum of a {cores} vCPU worker; heap raised to {heap} GB"
    return int(memory_gb) if memory_gb == int(memory_gb) else int(memory_gb + 0.999), ""


# ---------------------------------------------------------------------------
# Loading cluster data
# ---------------------------------------------------------------------------

def load_cluster(path: str) -> dict:
    """Read a cluster dump. Accepts either the merged form

        {"Cluster": {...}, "Steps": [...], "BootstrapActions": [...],
         "InstanceGroups": [...] or "InstanceFleets": [...]}

    or a bare `describe-cluster` output (then steps and bootstrap actions are
    treated as unknown, not as empty).
    """
    data = json.loads(Path(path).read_text())
    if "Cluster" not in data:
        raise ValueError(f"{path}: expected a describe-cluster output with a 'Cluster' key")
    data.setdefault("Steps", None)
    data.setdefault("BootstrapActions", None)
    return data


def _client(service: str, region: Optional[str] = None):
    """boto3 client with adaptive retries (fleet scans hit EMR API rate limits)."""
    import boto3
    from botocore.config import Config
    return boto3.client(service, region_name=region,
                        config=Config(retries={"max_attempts": 10, "mode": "adaptive"}))


def fetch_cluster(cluster_id: str, region: Optional[str] = None) -> dict:
    """Read a cluster with read-only EMR calls."""
    emr = _client("emr", region)
    out = {"Cluster": emr.describe_cluster(ClusterId=cluster_id)["Cluster"]}

    def pages(method, key, **kw):
        items = []
        for page in emr.get_paginator(method).paginate(ClusterId=cluster_id, **kw):
            items.extend(page.get(key, []))
        return items

    out["Steps"] = pages("list_steps", "Steps")
    out["BootstrapActions"] = pages("list_bootstrap_actions", "BootstrapActions")
    if out["Cluster"].get("InstanceCollectionType") == "INSTANCE_FLEET":
        out["InstanceFleets"] = pages("list_instance_fleets", "InstanceFleets")
    else:
        out["InstanceGroups"] = pages("list_instance_groups", "InstanceGroups")
    return out


# ---------------------------------------------------------------------------
# Assess
# ---------------------------------------------------------------------------

@dataclass
class Finding:
    level: str          # READY / NEEDS_ATTENTION / NOT_READY
    area: str           # release, applications, bootstrap, step, security, network, ...
    message: str
    fix: str = ""


@dataclass
class StepAssessment:
    step_id: str
    name: str
    kind: str           # spark-submit, hive, custom-jar, script, streaming, s3-dist-cp, unknown
    level: str
    findings: List[Finding] = field(default_factory=list)


@dataclass
class ClusterAssessment:
    cluster_id: str
    name: str
    release: str
    level: str
    findings: List[Finding] = field(default_factory=list)
    steps: List[StepAssessment] = field(default_factory=list)

    def counts(self) -> Dict[str, int]:
        c = {READY: 0, ATTENTION: 0, NOT_READY: 0}
        for s in self.steps:
            c[s.level] += 1
        return c


def _worst(levels: Iterable[str]) -> str:
    return max(levels, key=lambda lv: _RANK[lv], default=READY)


def _release_tuple(label: str) -> Optional[Tuple[int, int]]:
    """(major, minor) for both label lines: emr-7.14.0 and emr-spark-8.2.0."""
    m = re.match(r"emr-(?:spark-)?(\d+)\.(\d+)", label or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def target_release(source_label: str) -> str:
    """The recommended release, or the source's own label when it is already newer."""
    src, rec = _release_tuple(source_label), _release_tuple(RECOMMENDED_RELEASE)
    if src and rec and src > rec:
        return source_label
    return RECOMMENDED_RELEASE


def _kerberos_finding(cluster: dict) -> Optional[Finding]:
    k = cluster.get("KerberosAttributes") or {}
    if not k:
        return None
    if k.get("Realm", "").upper() == "EC2.INTERNAL" and not (k.get("CrossRealmTrustPrincipalPassword")
                                                               or k.get("ADDomainJoinUser")):
        return Finding(ATTENTION, "security", "cluster-dedicated KDC (typical of the Lake Formation integration)",
                       "EMR Serverless authorises with the job execution role; enable fine-grained access "
                       "control on the application instead of Kerberos")
    return Finding(NOT_READY, "security", f"Kerberos with realm {k.get('Realm', '?')} (cross-realm or directory)",
                   "replace with IAM job execution roles and Lake Formation where needed")


def _configurations(cluster: dict) -> Dict[str, Dict[str, str]]:
    """Classification -> properties, flattening nested configurations."""
    out: Dict[str, Dict[str, str]] = {}

    def walk(items):
        for c in items or []:
            props = out.setdefault(c.get("Classification", ""), {})
            props.update({k: str(v) for k, v in (c.get("Properties") or {}).items()})
            walk(c.get("Configurations"))
    walk(cluster.get("Configurations"))
    return out


def _step_args(step: dict) -> List[str]:
    return [str(a) for a in (step.get("Config") or {}).get("Args") or []]


def step_kind(step: dict) -> str:
    cfg = step.get("Config") or {}
    jar = (cfg.get("Jar") or "").lower()
    args = _step_args(step)
    first = args[0].lower() if args else ""
    if "command-runner" in jar or jar.endswith("command-runner.jar"):
        if first in ("spark-submit", "spark-sql") or first.endswith("/spark-submit"):
            return "spark-submit"
        if first in ("hive-script", "hive"):
            return "hive"
        if first in ("s3-dist-cp", "s3distcp"):
            return "s3-dist-cp"
        if first == "hadoop-streaming":
            return "streaming"
        if first.endswith((".sh", ".py")) or first in ("bash", "sh", "python3", "python"):
            return "script"
        return "command"
    if "script-runner" in jar:
        return "script"
    if "streaming" in jar:
        return "streaming"
    if jar:
        return "custom-jar"
    return "unknown"


def parse_spark_submit(args: List[str]) -> dict:
    """Split spark-submit arguments into options, confs, entry point and app args."""
    takes_value = {"--class", "--name", "--jars", "--packages", "--py-files", "--files", "--archives",
                   "--conf", "--driver-memory", "--driver-cores", "--executor-memory", "--executor-cores",
                   "--num-executors", "--master", "--deploy-mode", "--properties-file", "--queue",
                   "--repositories", "--exclude-packages", "--driver-java-options",
                   "--driver-class-path", "--driver-library-path", "-c"}
    flag_to_conf = {"--driver-memory": "spark.driver.memory", "--driver-cores": "spark.driver.cores",
                    "--executor-memory": "spark.executor.memory", "--executor-cores": "spark.executor.cores",
                    "--num-executors": "spark.executor.instances", "--jars": "spark.jars",
                    "--py-files": "spark.submit.pyFiles", "--files": "spark.files",
                    "--archives": "spark.archives", "--packages": "spark.jars.packages",
                    "--master": "spark.master", "--deploy-mode": "spark.submit.deployMode",
                    "--queue": "spark.yarn.queue", "--name": "spark.app.name",
                    "--driver-java-options": "spark.driver.extraJavaOptions",
                    "--driver-class-path": "spark.driver.extraClassPath",
                    "--repositories": "spark.jars.repositories"}
    a = list(args)
    if a and (a[0] in ("spark-submit", "spark-sql") or a[0].endswith("/spark-submit")):
        a = a[1:]
    opts, confs, i = {}, {}, 0
    while i < len(a):
        tok = a[i]
        if tok.startswith("--") and "=" in tok and tok.split("=", 1)[0] in takes_value:
            tok, val = tok.split("=", 1)
            a[i:i + 1] = [tok, val]
        if tok in ("--conf", "-c") and i + 1 < len(a):
            k, _, v = a[i + 1].partition("=")
            confs[k.strip()] = v.strip()
            i += 2
        elif tok in takes_value and i + 1 < len(a):
            if tok in flag_to_conf:
                confs[flag_to_conf[tok]] = a[i + 1]
            opts[tok] = a[i + 1]
            i += 2
        elif tok.startswith("--"):
            opts[tok] = True
            i += 1
        else:
            break
    entry = a[i] if i < len(a) else ""
    return {"options": opts, "confs": confs, "entry_point": entry, "entry_args": a[i + 1:]}


def _non_s3_uris(values: Iterable[str]) -> List[str]:
    bad = []
    for v in values:
        for part in re.split(r"[,\s]+", str(v)):
            if re.match(r"^(hdfs|file|viewfs)://", part) or (part.startswith("/") and not part.startswith("/usr/lib/")):
                bad.append(part)
    return bad


def assess_step(step: dict, cluster_confs: Dict[str, str]) -> StepAssessment:
    kind = step_kind(step)
    sa = StepAssessment(step.get("Id", ""), step.get("Name", ""), kind, READY)
    f = sa.findings
    if kind == "spark-submit":
        parsed = parse_spark_submit(_step_args(step))
        entry = parsed["entry_point"]
        if not entry:
            f.append(Finding(NOT_READY, "step", "no application jar or script found in the spark-submit arguments"))
        elif not entry.startswith("s3://"):
            f.append(Finding(NOT_READY, "step", f"entry point {entry} is not on S3",
                             "upload the jar or script to S3 and use the s3:// path"))
        bad = _non_s3_uris([entry] + list(parsed["entry_args"]) +
                           [v for k, v in parsed["confs"].items() if k in _PATH_KEYS and k.endswith(("jars", "files", "archives", "pyFiles"))])
        bad = [b for b in bad if b != entry]
        if bad:
            f.append(Finding(ATTENTION, "data", f"HDFS or local paths in the step: {', '.join(sorted(set(bad))[:5])}",
                             "move the data to S3 or confirm these are not paths"))
        confs = dict(cluster_confs)
        confs.update(parsed["confs"])
        for k, v in confs.items():
            action, _, _, reason = classify_conf(k, v, _conf_context(confs))
            if action == DECIDE:
                f.append(Finding(ATTENTION, "spark-conf", f"{k}: {reason}"))
        if "--packages" in parsed["options"]:
            f.append(Finding(ATTENTION, "dependencies", "--packages resolves from Maven at run time",
                             "Serverless needs outbound internet (networkConfiguration with a NAT) or the jars on S3"))
    elif kind == "hive":
        f.append(Finding(ATTENTION, "step", "Hive step: runs on a separate HIVE application on Serverless",
                         "create a HIVE application and pass the script with the hive driver"))
    elif kind == "s3-dist-cp":
        f.append(Finding(NOT_READY, "step", "S3DistCp is a Hadoop tool with no Serverless equivalent",
                         "use an S3 batch copy, AWS DataSync, or rewrite as a Spark job"))
    elif kind == "streaming":
        f.append(Finding(NOT_READY, "step", "Hadoop streaming (MapReduce) does not run on Serverless",
                         "rewrite as a Spark job"))
    elif kind in ("script", "command"):
        f.append(Finding(NOT_READY, "step", "shell or command step runs on the cluster primary node",
                         "move the logic into the Spark job or an orchestrator (Step Functions, MWAA)"))
    elif kind == "custom-jar":
        f.append(Finding(ATTENTION, "step", "custom JAR step: works only if it is a Spark application",
                         "submit it with spark-submit semantics (entry point + --class)"))
    else:
        f.append(Finding(ATTENTION, "step", "could not tell what this step runs"))
    sa.level = _worst(x.level for x in f)
    return sa


def assess_cluster(data: dict) -> ClusterAssessment:
    c = data["Cluster"]
    release = c.get("ReleaseLabel", "")
    ca = ClusterAssessment(c.get("Id", ""), c.get("Name", ""), release, READY)
    f = ca.findings
    if data.get("_error"):
        ca.level = ATTENTION
        f.append(Finding(ATTENTION, "input", f"could not read the cluster: {data['_error']}", "re-run assess on it"))
        return ca

    rel = _release_tuple(release)
    if rel is None:
        f.append(Finding(ATTENTION, "release", f"unknown release label '{release}'"))
    elif rel < MIN_SERVERLESS_RELEASE:
        f.append(Finding(NOT_READY, "release", f"{release} predates EMR Serverless (6.6.0+)",
                         f"upgrade the code to Spark 3 and target {RECOMMENDED_RELEASE}"))
    else:
        f.append(Finding(READY, "release", f"{release} -> use {target_release(release)} "
                         "or the latest available release"))

    apps = {a.get("Name", "").lower() for a in c.get("Applications") or []}
    others = sorted(apps - SERVERLESS_APPS - HARMLESS_APPS)
    if others:
        f.append(Finding(NOT_READY if not (apps & SERVERLESS_APPS) else ATTENTION, "applications",
                         f"applications with no Serverless equivalent: {', '.join(others)}",
                         "keep those workloads on EC2 or move them to their managed service"))

    if c.get("CustomAmiId"):
        f.append(Finding(ATTENTION, "image", f"custom AMI {c['CustomAmiId']}",
                         "rebuild the needed packages into an EMR Serverless custom image"))
    bas = data.get("BootstrapActions")
    if bas:
        names = ", ".join(b.get("Name", "?") for b in bas[:5])
        f.append(Finding(ATTENTION, "bootstrap", f"{len(bas)} bootstrap action(s): {names}",
                         "move package installs into a custom image or --archives; drop host tuning"))
    elif bas is None:
        f.append(Finding(ATTENTION, "bootstrap", "bootstrap actions unknown (not in the input)"))

    kerb = _kerberos_finding(c)
    if kerb:
        f.append(kerb)
    elif "kerberos" in json.dumps(c.get("SecurityConfiguration") or "").lower():
        f.append(Finding(NOT_READY, "security", "Kerberos authentication",
                         "replace with IAM job execution roles and Lake Formation where needed"))
    if c.get("SecurityConfiguration"):
        f.append(Finding(ATTENTION, "security", f"security configuration '{c['SecurityConfiguration']}'",
                         "map encryption settings to the application and job run configuration"))

    groups = (data.get("InstanceGroups") or []) + (data.get("InstanceFleets") or [])
    types = _instance_types(groups)
    if any(re.match(r"^(p\d|g\d|g\d\w?|inf\d|trn\d)", t) for t in types):
        f.append(Finding(NOT_READY, "compute", f"GPU or accelerator instances: {', '.join(sorted(types))}",
                         "EMR Serverless workers have no GPUs"))

    confs = _configurations(c)
    if confs.get("hive-site", {}).get("hive.metastore.uris") or \
            confs.get("spark-hive-site", {}).get("hive.metastore.uris"):
        f.append(Finding(ATTENTION, "network", "external Thrift Hive metastore",
                         "add networkConfiguration (subnets, security groups) or move to the Glue Data Catalog"))
    if any(k.startswith("fs.s3.consistent") for k in confs.get("emrfs-site", {})):
        f.append(Finding(READY, "storage", "EMRFS consistent view is set; it is obsolete and is dropped"))

    steps = data.get("Steps")
    spark_defaults = confs.get("spark-defaults", {})
    if steps is None:
        f.append(Finding(ATTENTION, "steps", "steps unknown (not in the input)"))
    elif not steps:
        f.append(Finding(ATTENTION, "steps", "no steps: work is submitted another way (notebooks, Livy, SSH)",
                         "find the submitting system and point it at StartJobRun"))
    for s in steps or []:
        ca.steps.append(assess_step(s, spark_defaults))

    ca.level = _worst([x.level for x in f] + [s.level for s in ca.steps])
    return ca


def _instance_types(groups: List[dict]) -> List[str]:
    types = []
    for g in groups:
        if g.get("InstanceType"):
            types.append(g["InstanceType"])
        for spec in g.get("InstanceTypeSpecifications") or []:
            types.append(spec.get("InstanceType", ""))
    return [t for t in types if t]


# ---------------------------------------------------------------------------
# Translate
# ---------------------------------------------------------------------------

@dataclass
class ConfDecision:
    key: str
    before: str
    action: str
    after_key: str
    after: str
    reason: str
    source: str = "static"     # static | measured (from the Fine Tuner)


def _conf_context(confs: Dict[str, str]) -> dict:
    return {
        "dynamic_allocation": confs.get("spark.dynamicAllocation.enabled", "true").lower() != "false",
        "executor_cores": confs.get("spark.executor.cores"),
        "driver_cores": confs.get("spark.driver.cores"),
        "executor_overhead_gb": _mem_gb(confs["spark.executor.memoryOverhead"]) if confs.get("spark.executor.memoryOverhead") else None,
        "driver_overhead_gb": _mem_gb(confs["spark.driver.memoryOverhead"]) if confs.get("spark.driver.memoryOverhead") else None,
    }


def translate_confs(confs: Dict[str, str], measured: Optional[Dict[str, str]] = None) -> List[ConfDecision]:
    """Classify every property, then let measured values override sizing keys."""
    ctx = _conf_context(confs)
    decisions = []
    for k in sorted(confs):
        action, nk, nv, why = classify_conf(k, confs[k], ctx)
        decisions.append(ConfDecision(k, confs[k], action, nk, nv, why))
    if measured:
        by_key = {d.after_key: d for d in decisions if d.action in (CARRY, TRANSLATE)}
        for k, v in sorted(measured.items()):
            if k in by_key and by_key[k].after != v:
                d = by_key[k]
                d.action, d.after, d.source = TRANSLATE, v, "measured"
                d.reason = f"sized from the measured EC2 run (static translation gave {d.after if d.after else '-'})"
            elif k not in by_key:
                decisions.append(ConfDecision(k, "", TRANSLATE, k, v, "added from the measured EC2 run", "measured"))
    return decisions


def _effective(decisions: List[ConfDecision]) -> Dict[str, str]:
    return {d.after_key: d.after for d in decisions if d.action in (CARRY, TRANSLATE)}


def _app_capacity(groups: List[dict], decisions: List[ConfDecision]) -> dict:
    """maximumCapacity from the EC2 core/task capacity, rounded up, plus headroom for the driver."""
    vcpu = mem = 0
    for g in groups:
        if (g.get("InstanceGroupType") or g.get("InstanceFleetType")) == "MASTER":
            continue
        count = g.get("RunningInstanceCount") or g.get("RequestedInstanceCount") or \
            (g.get("TargetOnDemandCapacity", 0) + g.get("TargetSpotCapacity", 0))
        v, m = _instance_shape(g.get("InstanceType") or
                               ((g.get("InstanceTypeSpecifications") or [{}])[0]).get("InstanceType", ""))
        vcpu += v * (count or 0)
        mem += m * (count or 0)
    eff = _effective(decisions)
    if not vcpu:
        cores = _int(eff.get("spark.executor.cores"), 4)
        execs = _int(eff.get("spark.dynamicAllocation.maxExecutors"), 50)
        vcpu, mem = cores * execs, cores * execs * 8
    # On EC2 the driver ran inside that capacity (cluster mode) or on the primary
    # node; on Serverless it is a separate worker, so add it on top.
    driver = _fit_cores(_int(eff.get("spark.driver.cores"), 4))
    vcpu = max(16, int(vcpu * 1.2 + driver + 15) // 16 * 16)
    mem = max(64, int(mem * 1.2 + WORKER_MEMORY_GB[driver][1] + 63) // 64 * 64)
    return {"cpu": f"{vcpu} vCPU", "memory": f"{mem} GB", "disk": f"{max(1000, vcpu * 50)} GB"}


# vCPU and memory GiB for common EC2 families/sizes, by size suffix and memory ratio.
_SIZE_VCPU = {"medium": 1, "large": 2, "xlarge": 4, "2xlarge": 8, "4xlarge": 16, "8xlarge": 32,
              "9xlarge": 36, "12xlarge": 48, "16xlarge": 64, "18xlarge": 72, "24xlarge": 96,
              "32xlarge": 128, "48xlarge": 192, "metal": 96}
_FAMILY_GB_PER_VCPU = {"c": 2, "m": 4, "r": 8, "x": 16, "z": 8, "i": 8, "d": 4, "h": 4}


def _instance_shape(itype: str) -> Tuple[int, int]:
    m = re.match(r"^([a-z]+)\d+[a-z-]*\.(\w+)$", itype or "")
    if not m:
        return 0, 0
    fam, size = m.group(1)[0], m.group(2)
    v = _SIZE_VCPU.get(size, 0)
    return v, v * _FAMILY_GB_PER_VCPU.get(fam, 4)


def _network_config(cluster: dict, needs_vpc: bool) -> Optional[dict]:
    if not needs_vpc:
        return None
    ec2 = cluster.get("Ec2InstanceAttributes") or {}
    subnets = ec2.get("RequestedEc2SubnetIds") or ([ec2["Ec2SubnetId"]] if ec2.get("Ec2SubnetId") else [])
    sgs = [s for s in [ec2.get("EmrManagedSlaveSecurityGroup")] + list(ec2.get("AdditionalSlaveSecurityGroups") or []) if s]
    return {"subnetIds": subnets, "securityGroupIds": sgs} if subnets else None


def translate_cluster(data: dict, measured: Optional[Dict[str, Dict[str, str]]] = None) -> dict:
    """Build the migration plan. `measured` maps step id or name -> Fine Tuner spark_configs."""
    c = data["Cluster"]
    assessment = assess_cluster(data)
    confs = _configurations(c)
    spark_defaults = confs.get("spark-defaults", {})
    needs_vpc = any(f.area == "network" for f in assessment.findings)
    groups = (data.get("InstanceGroups") or []) + (data.get("InstanceFleets") or [])

    jobs = []
    for step, sa in zip(data.get("Steps") or [], assessment.steps):
        if sa.kind != "spark-submit":
            jobs.append({"step_id": sa.step_id, "name": sa.name, "kind": sa.kind, "level": sa.level,
                         "skipped": "only spark-submit steps are translated to StartJobRun"})
            continue
        parsed = parse_spark_submit(_step_args(step))
        merged = dict(spark_defaults)
        merged.update(parsed["confs"])
        m = (measured or {}).get(sa.step_id) or (measured or {}).get(sa.name)
        decisions = translate_confs(merged, m)
        eff = _effective(decisions)
        eff.setdefault("spark.dynamicAllocation.enabled", "true")
        if parsed["options"].get("--class"):
            eff["spark.class"] = parsed["options"]["--class"]
        jobs.append({
            "step_id": sa.step_id, "name": sa.name, "kind": sa.kind, "level": sa.level,
            "decisions": [asdict(d) for d in decisions],
            "start_job_run": {
                "name": sa.name or sa.step_id,
                "jobDriver": {"sparkSubmit": {
                    "entryPoint": parsed["entry_point"],
                    "entryPointArguments": parsed["entry_args"],
                    "sparkSubmitParameters": _submit_params(eff),
                }},
                "configurationOverrides": _overrides(c),
            },
        })

    all_decisions = [ConfDecision(**d) for j in jobs for d in j.get("decisions", [])]
    app = {
        "name": f"{(c.get('Name') or c.get('Id') or 'migrated')[:50]}-serverless",
        "releaseLabel": target_release(c.get("ReleaseLabel", "")),
        "type": "SPARK",
        "maximumCapacity": _app_capacity(groups, all_decisions),
        "autoStartConfiguration": {"enabled": True},
        "autoStopConfiguration": {"enabled": True, "idleTimeoutMinutes": 15},
        "tags": {"migrated-from": c.get("Id", "")},
    }
    net = _network_config(c, needs_vpc)
    if net:
        app["networkConfiguration"] = net
    if any(f.area in ("image", "bootstrap") and f.level != READY and "unknown" not in f.message
           for f in assessment.findings):
        app["imageConfiguration"] = {"imageUri": "<ECR image built from the bootstrap actions / custom AMI>"}
    return {"source_cluster": c.get("Id", ""), "source_release": c.get("ReleaseLabel", ""),
            "assessment": _assessment_dict(assessment), "application": app, "jobs": jobs}


def _overrides(cluster: dict) -> dict:
    log_uri = (cluster.get("LogUri") or "").replace("s3n://", "s3://")
    if log_uri.startswith("s3://"):
        return {"monitoringConfiguration": {"s3MonitoringConfiguration": {
            "logUri": log_uri.rstrip("/") + "/serverless/"}}}
    return {}


def _submit_params(eff: Dict[str, str]) -> str:
    parts = []
    cls = eff.pop("spark.class", None)
    if cls:
        parts += ["--class", cls]
    for k in sorted(eff):
        parts += ["--conf", f"{k}={eff[k]}"]
    return " ".join(shlex.quote(p) for p in parts)


def _assessment_dict(a: ClusterAssessment) -> dict:
    d = asdict(a)
    d["counts"] = a.counts()
    return d


# ---------------------------------------------------------------------------
# Review report
# ---------------------------------------------------------------------------

def render_review(plan: dict) -> str:
    a = plan["assessment"]
    lines = [f"# Migration review: {a['name'] or a['cluster_id']} ({a['cluster_id']})", "",
             f"Overall: **{a['level']}** · source {plan['source_release']} -> {plan['application']['releaseLabel']}",
             "", "Nothing in the EC2 cluster is changed. Review each item, then run `validate`.", "",
             "## Cluster findings", ""]
    for f in a["findings"]:
        lines.append(f"- **{f['level']}** [{f['area']}] {f['message']}" + (f" -> {f['fix']}" if f["fix"] else ""))
    lines += ["", "## Application", "", "```json", json.dumps(plan["application"], indent=2), "```"]
    for j in plan["jobs"]:
        lines += ["", f"## Step {j['name']} ({j['step_id']}): {j['level']}", ""]
        if j.get("skipped"):
            lines.append(f"Not translated ({j['kind']}): {j['skipped']}.")
            continue
        sa = next((s for s in a["steps"] if s["step_id"] == j["step_id"]), None)
        for f in (sa or {}).get("findings", []):
            lines.append(f"- **{f['level']}** [{f['area']}] {f['message']}" + (f" -> {f['fix']}" if f["fix"] else ""))
        groups = {CARRY: [], TRANSLATE: [], DECIDE: [], DROP: []}
        for d in j["decisions"]:
            groups[d["action"]].append(d)
        titles = {TRANSLATE: "Will change", DECIDE: "Needs your decision (left out of the plan)",
                  DROP: "Dropped", CARRY: "Carried over unchanged"}
        for act in (TRANSLATE, DECIDE, DROP, CARRY):
            if not groups[act]:
                continue
            lines += ["", f"### {titles[act]} ({len(groups[act])})", "", "| Property | Before | After | Why |",
                      "|---|---|---|---|"]
            for d in groups[act]:
                after = d["after"] if act in (CARRY, TRANSLATE) else "-"
                key = d["key"] if d["key"] == d["after_key"] else f"{d['key']} -> {d['after_key']}"
                src = " (measured)" if d.get("source") == "measured" else ""
                lines.append(f"| `{key}` | `{_cell(d['before'])}` | `{_cell(after)}` | {d['reason']}{src} |")
        lines += ["", "StartJobRun request:", "", "```json", json.dumps(j["start_job_run"], indent=2), "```"]
    return "\n".join(lines) + "\n"


def _cell(v: str) -> str:
    v = str(v).replace("|", "\\|")
    return v if len(v) <= 60 else v[:57] + "..."


def write_plan(plan: dict, out_dir: str) -> List[str]:
    out = Path(out_dir)
    (out / "jobs").mkdir(parents=True, exist_ok=True)
    written = []
    for name, obj in (("plan.json", plan), ("application.json", plan["application"])):
        (out / name).write_text(json.dumps(obj, indent=2))
        written.append(str(out / name))
    for j in plan["jobs"]:
        if "start_job_run" in j:
            p = out / "jobs" / f"{_safe(j['step_id'] or j['name'])}.json"
            p.write_text(json.dumps(j["start_job_run"], indent=2))
            written.append(str(p))
    (out / "REVIEW.md").write_text(render_review(plan))
    written.append(str(out / "REVIEW.md"))
    return written


def _safe(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", s)[:80] or "job"


# ---------------------------------------------------------------------------
# Fleet
# ---------------------------------------------------------------------------

def fleet_summary(assessments: List[ClusterAssessment]) -> dict:
    by_level = {READY: 0, ATTENTION: 0, NOT_READY: 0}
    steps = {READY: 0, ATTENTION: 0, NOT_READY: 0}
    blockers: Dict[str, int] = {}
    for a in assessments:
        by_level[a.level] += 1
        for k, v in a.counts().items():
            steps[k] += v
        msgs = [f for f in a.findings if f.level != READY] + \
               [f for s in a.steps for f in s.findings if f.level != READY]
        for f in {(f.level, f.area, _generic(f.message)) for f in msgs}:
            blockers[f"{f[0]} [{f[1]}] {f[2]}"] = blockers.get(f"{f[0]} [{f[1]}] {f[2]}", 0) + 1
    top = sorted(blockers.items(), key=lambda kv: (-kv[1], kv[0]))[:15]
    return {"clusters": len(assessments), "clusters_by_level": by_level, "steps_by_level": steps,
            "top_blockers": [{"finding": k, "clusters": v} for k, v in top],
            "rows": [{"cluster_id": a.cluster_id, "name": a.name, "release": a.release, "level": a.level,
                      **{f"steps_{k.lower()}": v for k, v in a.counts().items()}} for a in assessments]}


def _generic(msg: str) -> str:
    """Strip identifiers and names so the same blocker groups across clusters."""
    msg = re.sub(r"s3://\S+|hdfs://\S+|(?<![\w:])/\S+", "<path>", msg)
    msg = re.sub(r"\b(ami|j|s|sg|subnet)-[0-9A-Za-z]+\b", "<id>", msg)
    msg = re.sub(r"'[^']*'", "<name>", msg)
    msg = re.sub(r"(bootstrap action\(s\)|applications with no Serverless equivalent|instances):.*$",
                 r"\1: ...", msg)
    if msg.startswith("spark."):
        msg = re.sub(r"^\S+: ", "<property>: ", msg)
    return re.sub(r"\b\d+(\.\d+)*\b", "N", msg)


def render_fleet(summary: dict) -> str:
    s = summary
    lines = ["# EMR on EC2 -> EMR Serverless fleet readiness", "",
             f"Clusters: {s['clusters']} · ready {s['clusters_by_level'][READY]} · needs attention "
             f"{s['clusters_by_level'][ATTENTION]} · not ready {s['clusters_by_level'][NOT_READY]}", "",
             f"Steps: ready {s['steps_by_level'][READY]} · needs attention {s['steps_by_level'][ATTENTION]} · "
             f"not ready {s['steps_by_level'][NOT_READY]}", "", "## Most common findings", "",
             "| Finding | Clusters |", "|---|---|"]
    lines += [f"| {b['finding']} | {b['clusters']} |" for b in s["top_blockers"]]
    lines += ["", "## Clusters", "", "| Cluster | Name | Release | Level | Steps ready / attention / not ready |",
              "|---|---|---|---|---|"]
    for r in sorted(s["rows"], key=lambda r: (_RANK[r["level"]], r["name"])):
        lines.append(f"| {r['cluster_id']} | {r['name']} | {r['release']} | {r['level']} | "
                     f"{r['steps_ready']} / {r['steps_needs_attention']} / {r['steps_not_ready']} |")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Validate
# ---------------------------------------------------------------------------

def static_checks(plan: dict) -> List[Finding]:
    """Checks that catch a plan EMR Serverless would reject or run badly, before anything runs."""
    out: List[Finding] = []
    app = plan["application"]
    rel = _release_tuple(app.get("releaseLabel", ""))
    if not rel or rel < MIN_SERVERLESS_RELEASE:
        out.append(Finding(NOT_READY, "release", f"release {app.get('releaseLabel')} is not an EMR Serverless release"))
    if "imageConfiguration" in app and "<" in app["imageConfiguration"].get("imageUri", ""):
        out.append(Finding(NOT_READY, "image", "imageConfiguration.imageUri is a placeholder",
                           "build and push the custom image, then set its ECR URI"))
    cap_vcpu = _int(str(app.get("maximumCapacity", {}).get("cpu", "0")).split()[0])
    for j in plan["jobs"]:
        if "start_job_run" not in j:
            continue
        sj = j["start_job_run"]["jobDriver"]["sparkSubmit"]
        label = j["name"] or j["step_id"]
        if not sj["entryPoint"].startswith("s3://"):
            out.append(Finding(NOT_READY, "step", f"{label}: entry point is not an s3:// path"))
        confs = _params_to_confs(sj["sparkSubmitParameters"])
        for k in confs:
            if k in _MANAGED_EXACT or any(k.startswith(p) for p in _MANAGED_PREFIX):
                out.append(Finding(NOT_READY, "spark-conf", f"{label}: {k} is managed by Serverless and must not be set"))
        for role in ("executor", "driver"):
            cores = _int(confs.get(f"spark.{role}.cores"), 4)
            if cores not in WORKER_MEMORY_GB:
                out.append(Finding(NOT_READY, "worker", f"{label}: {role} cores {cores} is not a worker size"))
                continue
            mem = _mem_gb(confs.get(f"spark.{role}.memory", "0"))
            if mem:
                over = _mem_gb(confs[f"spark.{role}.memoryOverhead"]) if confs.get(f"spark.{role}.memoryOverhead") \
                    else max(0.384, mem * MEMORY_OVERHEAD_FACTOR)
                lo, hi = WORKER_MEMORY_GB[cores]
                if not lo <= mem + over <= hi:
                    out.append(Finding(NOT_READY, "worker", f"{label}: {role} memory {mem:g} GB + overhead "
                                       f"{over:.1f} GB is outside {lo}-{hi} GB for {cores} vCPU"))
        disk = _mem_gb(confs.get("spark.emr-serverless.executor.disk", "0"))
        dtype = confs.get("spark.emr-serverless.executor.disk.type", "standard").lower()
        lo, hi = DISK_GB.get(dtype, DISK_GB["standard"])
        if disk and not lo <= disk <= hi:
            out.append(Finding(NOT_READY, "disk", f"{label}: {disk:g} GB {dtype} disk is outside {lo}-{hi} GB"))
        mx = _int(confs.get("spark.dynamicAllocation.maxExecutors"))
        cores = _int(confs.get("spark.executor.cores"), 4)
        if mx and cap_vcpu and mx * cores > cap_vcpu:
            out.append(Finding(ATTENTION, "capacity", f"{label}: maxExecutors x cores = {mx * cores} vCPU exceeds "
                               f"maximumCapacity {cap_vcpu} vCPU", "raise maximumCapacity or lower maxExecutors"))
        bad = _non_s3_uris([v for k, v in confs.items() if k in ("spark.jars", "spark.files", "spark.archives",
                                                                  "spark.submit.pyFiles")])
        if bad:
            out.append(Finding(NOT_READY, "dependencies", f"{label}: non-S3 dependencies {', '.join(bad[:3])}"))
        undecided = [d["key"] for d in j["decisions"] if d["action"] == DECIDE]
        if undecided:
            out.append(Finding(ATTENTION, "review", f"{label}: {len(undecided)} propert(ies) still need a decision: "
                               f"{', '.join(undecided[:5])}"))
    if not out:
        out.append(Finding(READY, "plan", "all static checks passed"))
    return out


def _params_to_confs(params: str) -> Dict[str, str]:
    toks = shlex.split(params or "")
    confs = {}
    for i, t in enumerate(toks):
        if t == "--conf" and i + 1 < len(toks):
            k, _, v = toks[i + 1].partition("=")
            confs[k] = v
    return confs


def remap_outputs(args: List[str], mapping: List[Tuple[str, str]]) -> Tuple[List[str], int]:
    """Point output-looking arguments at a scratch prefix so a trial never writes production data."""
    out, n = [], 0
    for a in args:
        new = a
        for src, dst in mapping:
            if src in new:
                new = new.replace(src, dst)
        n += new != a
        out.append(new)
    return out, n


def trial_run(plan: dict, plan_dir: str, role_arn: str, mapping: List[Tuple[str, str]],
              region: Optional[str] = None, timeout_s: int = 6 * 3600) -> dict:
    """Create the application, run each translated job once, and record what was created."""
    emr = _client("emr-serverless", region)
    app_def = dict(plan["application"])
    app_def["name"] = (app_def["name"] + "-trial")[:64]
    app_def.setdefault("tags", {})["migration-trial"] = "true"
    app_id = emr.create_application(**app_def)["applicationId"]
    record = {"application_id": app_id, "region": region, "runs": []}
    Path(plan_dir, "trial.json").write_text(json.dumps(record, indent=2))
    for j in plan["jobs"]:
        if "start_job_run" not in j:
            continue
        req = json.loads(json.dumps(j["start_job_run"]))
        sj = req["jobDriver"]["sparkSubmit"]
        sj["entryPointArguments"], changed = remap_outputs(sj["entryPointArguments"], mapping)
        # Outputs can also live in properties (catalog warehouses, checkpoint dirs).
        [sj["sparkSubmitParameters"]], changed_p = remap_outputs([sj["sparkSubmitParameters"]], mapping)
        changed += changed_p
        if mapping and not changed:
            record["runs"].append({"step": j["name"], "skipped": "no argument matched --output-prefix-map; "
                                   "not run, to avoid writing to the original output"})
            continue
        rid = emr.start_job_run(applicationId=app_id, executionRoleArn=role_arn, **req)["jobRunId"]
        record["runs"].append({"step": j["name"], "step_id": j["step_id"], "job_run_id": rid})
        Path(plan_dir, "trial.json").write_text(json.dumps(record, indent=2))
    deadline = time.time() + timeout_s
    for r in record["runs"]:
        if "job_run_id" not in r:
            continue
        while True:
            jr = emr.get_job_run(applicationId=app_id, jobRunId=r["job_run_id"])["jobRun"]
            if jr["state"] in ("SUCCESS", "FAILED", "CANCELLED") or time.time() > deadline:
                break
            time.sleep(30)
        b = jr.get("billedResourceUtilization") or {}
        r.update({"state": jr["state"], "duration_s": jr.get("totalExecutionDurationSeconds"),
                  "vcpu_hours": b.get("vCPUHour"), "memory_gb_hours": b.get("memoryGBHour"),
                  "storage_gb_hours": b.get("storageGBHour"), "details": jr.get("stateDetails", "")[:300]})
    Path(plan_dir, "trial.json").write_text(json.dumps(record, indent=2))
    return record


def compare_with_baseline(record: dict, steps: List[dict]) -> List[dict]:
    """Serverless trial vs the EC2 step it replaces (duration and outcome)."""
    by_id = {s.get("Id"): s for s in steps or []}
    rows = []
    for r in record.get("runs", []):
        s = by_id.get(r.get("step_id"), {})
        tl = (s.get("Status") or {}).get("Timeline") or {}
        ec2_s = None
        if tl.get("StartDateTime") and tl.get("EndDateTime"):
            ec2_s = _seconds_between(tl["StartDateTime"], tl["EndDateTime"])
        rows.append({"step": r.get("step"), "ec2_state": (s.get("Status") or {}).get("State"),
                     "ec2_duration_s": ec2_s, "serverless_state": r.get("state"),
                     "serverless_duration_s": r.get("duration_s"),
                     "duration_change_pct": round(100 * (r["duration_s"] - ec2_s) / ec2_s, 1)
                     if ec2_s and r.get("duration_s") else None})
    return rows


def _seconds_between(a, b) -> Optional[float]:
    from datetime import datetime
    try:
        pa = a if hasattr(a, "timestamp") else datetime.fromisoformat(str(a).replace("Z", "+00:00"))
        pb = b if hasattr(b, "timestamp") else datetime.fromisoformat(str(b).replace("Z", "+00:00"))
        return (pb - pa).total_seconds()
    except ValueError:
        return None


def revert_trial(plan_dir: str, region: Optional[str] = None) -> str:
    """Delete only the trial application recorded in trial.json. The EC2 cluster is never touched."""
    rec = json.loads(Path(plan_dir, "trial.json").read_text())
    emr = _client("emr-serverless", region or rec.get("region"))
    app_id = rec["application_id"]
    tags = emr.list_tags_for_resource(resourceArn=emr.get_application(applicationId=app_id)["application"]["arn"])
    if tags.get("tags", {}).get("migration-trial") != "true":
        raise SystemExit(f"{app_id} is not tagged migration-trial=true; refusing to delete it")
    app = emr.get_application(applicationId=app_id)["application"]
    if app["state"] not in ("STOPPED", "CREATED", "TERMINATED"):
        emr.stop_application(applicationId=app_id)
        for _ in range(60):
            if emr.get_application(applicationId=app_id)["application"]["state"] == "STOPPED":
                break
            time.sleep(10)
    emr.delete_application(applicationId=app_id)
    return app_id


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _load_measured(path: Optional[str]) -> Optional[Dict[str, Dict[str, str]]]:
    """Fine Tuner recommendations keyed by step id/name (falls back to application name)."""
    if not path:
        return None
    recs = json.loads(Path(path).read_text())
    recs = recs if isinstance(recs, list) else [recs]
    out = {}
    for r in recs:
        for key in (r.get("step_id"), r.get("application_name"), r.get("job_id")):
            if key:
                out[str(key)] = {k: v for k, v in r.get("spark_configs", {}).items()
                                 if not k.startswith("spark.sql.catalog.")}
    return out


def _input(args) -> dict:
    if getattr(args, "cluster_file", None):
        return load_cluster(args.cluster_file)
    if getattr(args, "cluster_id", None):
        return fetch_cluster(args.cluster_id, args.region)
    raise SystemExit("give --cluster-file or --cluster-id")


def _print_findings(findings: List[Finding], indent: str = "  "):
    for f in findings:
        print(f"{indent}{f.level:<16} [{f.area}] {f.message}" + (f"\n{indent}{'':<16}  fix: {f.fix}" if f.fix else ""))


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="EMR on EC2 to EMR Serverless migration assistant")
    sub = p.add_subparsers(dest="cmd", required=True)

    def src(sp):
        g = sp.add_mutually_exclusive_group(required=True)
        g.add_argument("--cluster-file", help="merged JSON of describe-cluster / list-steps / list-bootstrap-actions / instance groups")
        g.add_argument("--cluster-id", help="read the cluster live with read-only EMR calls")
        sp.add_argument("--region")

    a = sub.add_parser("assess", help="classify a cluster and its steps")
    src(a)
    a.add_argument("--json", action="store_true")

    t = sub.add_parser("translate", help="write an EMR Serverless plan and a review report")
    src(t)
    t.add_argument("--output-dir", required=True)
    t.add_argument("--event-log-recommendations",
                   help="Fine Tuner cost output for these steps; measured sizing replaces static sizing")

    f = sub.add_parser("fleet", help="readiness across many clusters")
    g = f.add_mutually_exclusive_group(required=True)
    g.add_argument("--cluster-dir", help="directory of cluster JSON dumps")
    g.add_argument("--live", action="store_true", help="list clusters with read-only EMR calls")
    f.add_argument("--states", default="WAITING,RUNNING", help="cluster states to include with --live")
    f.add_argument("--created-after", help="with --live, only clusters created on or after this date (YYYY-MM-DD)")
    f.add_argument("--limit", type=int, default=200, help="with --live, assess at most this many clusters")
    f.add_argument("--region")
    f.add_argument("--output", help="write the markdown summary here (JSON next to it)")

    v = sub.add_parser("validate", help="static checks, then an optional watched trial run")
    v.add_argument("--plan-dir", required=True)
    v.add_argument("--trial", action="store_true", help="create a trial application and run each job once")
    v.add_argument("--application-role", help="execution role ARN for the trial runs")
    v.add_argument("--output-prefix-map", action="append", default=[],
                   help="SRC=DST rewrite for job arguments, so trials write to scratch (repeatable)")
    v.add_argument("--cluster-file", help="source cluster dump, to compare trial runs with the EC2 steps")
    v.add_argument("--revert", action="store_true", help="delete the trial application recorded in trial.json")
    v.add_argument("--region")

    args = p.parse_args(argv)

    if args.cmd == "assess":
        ca = assess_cluster(_input(args))
        if args.json:
            print(json.dumps(_assessment_dict(ca), indent=2))
            return 0
        print(f"{ca.cluster_id} {ca.name} ({ca.release}): {ca.level}")
        _print_findings(ca.findings)
        for s in ca.steps:
            print(f"  step {s.step_id} {s.name} [{s.kind}]: {s.level}")
            _print_findings(s.findings, "    ")
        return 0

    if args.cmd == "translate":
        plan = translate_cluster(_input(args), _load_measured(args.event_log_recommendations))
        for path in write_plan(plan, args.output_dir):
            print(path)
        print(f"overall: {plan['assessment']['level']} - read {args.output_dir}/REVIEW.md before validate")
        return 0

    if args.cmd == "fleet":
        if args.cluster_dir:
            datas = [load_cluster(str(pth)) for pth in sorted(Path(args.cluster_dir).glob("*.json"))]
        else:
            emr = _client("emr", args.region)
            kw = {"ClusterStates": args.states.split(",")}
            if args.created_after:
                from datetime import datetime
                kw["CreatedAfter"] = datetime.fromisoformat(args.created_after)
            ids = []
            for page in emr.get_paginator("list_clusters").paginate(**kw):
                ids += [c["Id"] for c in page["Clusters"]]
                if len(ids) >= args.limit:
                    break
            datas = []
            for i in ids[:args.limit]:
                try:
                    datas.append(fetch_cluster(i, args.region))
                except Exception as e:  # keep scanning; report the cluster instead of aborting
                    datas.append({"Cluster": {"Id": i, "Name": "", "ReleaseLabel": ""}, "_error": str(e)[:200]})
        summary = fleet_summary([assess_cluster(d) for d in datas])
        md = render_fleet(summary)
        if args.output:
            Path(args.output).write_text(md)
            Path(args.output).with_suffix(".json").write_text(json.dumps(summary, indent=2))
            print(args.output)
        else:
            print(md)
        return 0

    if args.cmd == "validate":
        plan = json.loads(Path(args.plan_dir, "plan.json").read_text())
        if args.revert:
            print(f"deleted trial application {revert_trial(args.plan_dir, args.region)}")
            return 0
        checks = static_checks(plan)
        print("static checks:")
        _print_findings(checks)
        blocked = any(c.level == NOT_READY for c in checks)
        if not args.trial:
            return 1 if blocked else 0
        if blocked:
            print("not running the trial: fix the NOT_READY checks first")
            return 1
        if not args.application_role:
            raise SystemExit("--trial needs --application-role")
        mapping = [tuple(m.split("=", 1)) for m in args.output_prefix_map]
        if not mapping:
            raise SystemExit("--trial needs at least one --output-prefix-map so the trial cannot write to "
                             "the job's real output")
        rec = trial_run(plan, args.plan_dir, args.application_role, mapping, args.region)
        steps = load_cluster(args.cluster_file).get("Steps") if args.cluster_file else []
        rows = compare_with_baseline(rec, steps)
        print(json.dumps({"trial": rec, "comparison": rows}, indent=2))
        print(f"trial application {rec['application_id']} kept for inspection; "
              f"remove it with: validate --plan-dir {args.plan_dir} --revert")
        return 0 if all(r.get("state") == "SUCCESS" for r in rec["runs"] if "job_run_id" in r) else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
