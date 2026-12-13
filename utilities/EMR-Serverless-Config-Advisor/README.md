# EMR Serverless Config Advisor

Right-size your Spark jobs on EMR Serverless. Two tools, one goal: optimal configurations without guesswork.

## The Two Tools

| Tool | What It Does | What It Needs |
|------|-------------|---------------|
| **`emr_s_tshirt_size.py`** | Generates safe, ready-to-run Spark configs | Your workload size and type |
| **`emr_s_fine_tuner.py`** | Produces precise cost and performance configs | A Spark event log |

Use the T-shirt sizer when you want configs fast. Use the Fine Tuner when you want configs tuned to your exact workload.

## Web UI

Both tools (and more) are available through a local web UI — see
[WEBUI_README.md](WEBUI_README.md) for setup. It adds:

- **Config Advisor page**: drag-and-drop raw Spark event logs (EMR Serverless
  or EMR on EC2; single files or zipped rolling directories) — extraction
  runs server-side. Results include bottleneck classification, cost/perf
  recommendations, run cost, Spark-UI-style query plans with per-operator
  failure attribution, and a recommended-vs-submitted config audit.
- **EC2 → Serverless migration**: EC2 logs are auto-detected and translated;
  upload an EC2 baseline plus a Serverless attempt for a migration-mode
  comparison.
- **Compare two runs**: metric deltas, config diff, and per-stage CPU-per-GB
  analysis to localize regressions.
- **Observability**: live driver/executor dashboards (heap, RSS, CPU, GC,
  disk, tasks) for metrics-enabled job runs, backed by a self-hosted
  Prometheus.
- **Ask AI** (optional): an embedded assistant that grounds its answers in
  the analyses, the EMR Serverless API, and live metrics.

```bash
pip install fastapi 'uvicorn[standard]' python-multipart jinja2 boto3
python3 app.py    # http://localhost:5000
```

### Screenshots

The home page lists your EMR Serverless applications and their recent job runs, with one-click **Optimize** and **Troubleshoot** actions per run, plus a **Size a new job** button that opens the T-shirt sizer:

![EMR Serverless Advisor home page showing applications, recent job runs with status, and Optimize and Troubleshoot actions per run](docs/images/home-page.png)

The Config Advisor page is the web front end for the Fine Tuner: drag and drop a raw Spark event log (or an extracted summary) for server-side analysis, and use the EC2→Serverless migration and compare-two-runs workflows on the same page:

![Config Advisor page with a drag-and-drop event log upload zone, an EC2 to EMR Serverless migration analyzer, and a compare-two-runs workflow](docs/images/config-advisor-page.png)

The Observability page shows live driver and executor dashboards for metrics-enabled job runs, backed by a self-hosted Prometheus. The resource overview tracks running jobs, stages, tasks, and executors; the driver panels chart heap used against heap max (the gap is your out-of-memory headroom), process RSS, CPU, and GC pressure:

![Observability page showing a live resource overview with 400 executors and driver charts for heap used, process RSS, CPU, and GC](docs/images/observability-driver.png)

Executor panels chart the same resources across every executor in the run, plus disk used by shuffle/spill/cached blocks and active tasks per executor — the active-tasks chart makes skew visible at a glance:

![Executor resource dashboards charting heap, RSS, CPU, GC, disk used, and active tasks across executors](docs/images/observability-executors.png)

A Spark job status section tracks jobs, stages, and tasks by status over the run, so you can watch completion progress and spot task failures as they happen:

![Spark job status dashboards showing jobs by status, stages by status, cumulative tasks completed, and task failures over time](docs/images/observability-job-status.png)

---

## T-Shirt Sizing

Pick a size. Get configs. Run your job.

```bash
python3 emr_s_tshirt_size.py --size M
```

That is the entire interface. One command, one decision.

Need spark-submit parameters you can paste directly into a `StartJobRun` call?

```bash
python3 emr_s_tshirt_size.py --size L --format spark-submit
```

Know your workload pattern? Add a sub-category:

```bash
python3 emr_s_tshirt_size.py --size L --sub-category Optimized
```

### Sizing Explode / Fan-Out Jobs

If your job has small input but produces massive intermediate data (EXPLODE, CROSS JOIN, array expansion), provide the shuffle volume or fan-out factor so the tool can size correctly:

```bash
# You know the shuffle volume (check Spark UI from a prior run):
python3 emr_s_tshirt_size.py --size S --input-size-gb 3 --shuffle-write-gb 4000

# You know the amplification factor (e.g. EXPLODE on 500-element arrays):
python3 emr_s_tshirt_size.py --size S --input-size-gb 3 --fan-out-factor 500
```

The tool auto-bumps the size and sub-category when shuffle signals indicate a heavier workload than the input size alone suggests.

### Migrating from EC2? Provide Your Current Runtime

If you know how long the job currently takes (from YARN UI, EMR Step history, or the EMR Serverless console), pass it in minutes. The tool will right-size executor count to match that runtime — no over-provisioning:

```bash
# Job currently takes 45 minutes on EC2:
python3 emr_s_tshirt_size.py --size L --target-duration-minutes 45

# Job takes 2 hours, with 5TB shuffle:
python3 emr_s_tshirt_size.py --size XL --target-duration-minutes 120 --shuffle-write-gb 5000
```

Without `--target-duration-minutes`, the tool uses generous defaults. With it, executor count is right-sized to match your target runtime.

### For Optimized Runs: Use the Fine Tuner

The T-shirt sizer is a starting point. After your first successful run, pass the event log to the Fine Tuner for precise, measured configs:

```bash
# First run — use T-shirt sizing:
python3 emr_s_tshirt_size.py --size L --sub-category Optimized --format spark-submit

# After the run completes, extract the event log and get precise configs:
python3 python_extractor.py --input s3://your-bucket/event-logs/app_id/ --output /tmp/extracted/
python3 emr_s_fine_tuner.py --input-path /tmp/extracted/
```

The Fine Tuner analyzes actual task metrics, shuffle volumes, spill, and memory utilization to produce configs that are typically 25–35% cheaper than the T-shirt sizer's configuration on the same workload — and substantially cheaper than untuned platform defaults (−75% on our full TPC-DS 3 TB evaluation) — while maintaining the same or better performance.

### Choosing Your Size

| Size | Input Data | Typical Duration |
|------|-----------|-----------------|
| **XS** | Under 5 GB | Under 5 minutes |
| **S** | 5 to 100 GB | 5 to 30 minutes |
| **M** | 100 GB to 1 TB | 15 to 60 minutes |
| **L** | 1 to 5 TB | 20 minutes to 2 hours |
| **XL** | Over 5 TB | 1 to 4 hours |

### Choosing a Sub-Category

Default is **General** — safe for any workload. Pick a specialized category only if your workload clearly matches:

| Sub-Category | The Pattern | Difference from General |
|---|---|---|
| **General** | Mixed workload, or you are not sure. Start here. | 1-wave partitions, 200G disk |
| **Optimized** | Heavy GROUP BY, multi-table JOINs, shuffle >1 TB or >30% of input, 20+ joins. | 2-wave partitions, shuffle-scaled disk (200G–2000G) |
| **IO-Optimized** | Tiny input that explodes into massive intermediate data (EXPLODE, CROSS JOIN). | Optimized + smaller workers × 2 executors for disk parallelism |
| **Iceberg-Maintenance** | File compaction, snapshot expiration, manifest rewrites. No business logic. | Fixed 4c/14G workers, scaled by file count |

For **Iceberg-Maintenance**, if you know the number of files to compact, just provide that — sizing is handled automatically:

```bash
python3 emr_s_tshirt_size.py --sub-category Iceberg-Maintenance --num-files 3000
```

Or pick a size manually based on file count:

| Files to Compact | Recommended Size |
|-----------------|-----------------|
| Under 500 | S |
| 500 to 5,000 | M |
| 5,000 to 20,000 | L |
| Over 20,000 | XL |

---

## Fine Tuner

When you have a Spark event log — from any prior run on EMR Serverless or EMR on EC2 — the Fine Tuner analyzes 80+ metrics and produces precisely sized configurations.

```bash
python3 emr_s_fine_tuner.py --input-path s3://your-bucket/event-logs/application_id/
```

It generates two outputs:
- **Cost-optimized** — minimum resources to complete reliably
- **Performance-optimized** — additional headroom for latency-sensitive workloads

### What It Analyzes

The Fine Tuner extracts task counts, stage-level shuffle and spill volumes, executor memory and CPU utilization, I/O timing breakdowns, and driver statistics. From these, it determines:

- Worker type (Small 4-core, Medium 8-core, or Large 16-core)
- Executor count and memory
- Shuffle partitions and advisory partition size
- Disk type and capacity
- Network and shuffle timeouts
- Broadcast join thresholds

### Running the Full Pipeline

Extract metrics, generate recommendations, and format for deployment in one command:

```bash
python3 pipeline_wrapper.py \
  --input s3://your-bucket/event-logs/ \
  --output /tmp/advisor-output/ \
  --format-job-config
```

Or step by step:

```bash
# Extract
python3 python_extractor.py --input s3://your-bucket/event-logs/ --output /tmp/extracted/

# Recommend
python3 emr_s_fine_tuner.py --input-path /tmp/extracted/

# Format for deployment
python3 format_to_job_config.py --input recommendations_cost_optimized.json --output job_config.json
```

---

## How They Work Together

The T-shirt sizer and Fine Tuner are complementary. Neither requires the other.

```
No event log available          Event log available
        │                              │
        ▼                              ▼
┌─────────────────┐          ┌──────────────────┐
│ emr_s_tshirt    │          │ emr_s_fine_tuner │
│ _size.py        │          │ .py              │
│                 │          │                  │
│ Input: size +   │          │ Input: event log │
│ sub-category    │          │ S3 path          │
│                 │          │                  │
│ Output: safe    │          │ Output: precise  │
│ configs         │          │ configs          │
└─────────────────┘          └──────────────────┘
```

A common pattern: use the T-shirt sizer for the initial run, then feed the resulting event log into the Fine Tuner for subsequent runs. But either tool stands alone.

---

## From Job Configs to Application Settings

The Fine Tuner sizes individual **jobs**. An EMR Serverless **application** has its own settings that span every job that runs on it — `maximumCapacity` (the cpu/memory/disk ceiling) and the optional pre-initialized "warm pool". `emr_s_app_consolidator.py` rolls up a set of per-job recommendations into recommended application settings.

```bash
# Point it at a Fine Tuner recommendations file (a list of per-job recs) or a directory of them:
python3 emr_s_app_consolidator.py --input recommendations_cost.json
```

Because the application ceiling depends on how many jobs run at once, you choose a concurrency model:

```bash
# Jobs never overlap — ceiling = the single largest job:
python3 emr_s_app_consolidator.py --input recs.json --concurrency sequential

# All jobs may run at once — ceiling = sum of every job:
python3 emr_s_app_consolidator.py --input recs.json --concurrency peak-concurrent

# At most N overlap — ceiling = sum of the N largest jobs:
python3 emr_s_app_consolidator.py --input recs.json --concurrency 3
```

It outputs a recommended `maximumCapacity` (with configurable `--headroom`, default 20%), a pre-initialized capacity suggestion based on the dominant worker shape and steady-state baseline, and consistency warnings when jobs span multiple architectures, release labels, or too many worker shapes for a single warm pool. Pair it with `lambda_orchestrator.py` (parallel extraction across a fleet of event logs) to go from a directory of logs straight to application-level settings.

## Migrating EMR on EC2 Clusters

`emr_migrate.py` moves Spark workloads from an EMR on EC2 cluster to EMR Serverless. It never changes the source cluster: every step either reads, writes local files, or (only with `--trial`) creates a separate trial application that `--revert` removes.

| Step | Command | What you get |
|------|---------|--------------|
| Assess | `assess --cluster-id j-XXXX` | The cluster and each step marked `READY`, `NEEDS_ATTENTION` or `NOT_READY`, with the reason and the fix |
| Translate | `translate --cluster-id j-XXXX --output-dir plan/` | `application.json`, one StartJobRun request per Spark step, and `REVIEW.md` |
| Fleet | `fleet --live` or `fleet --cluster-dir dumps/` | Readiness counts across clusters and the most common blockers |
| Validate | `validate --plan-dir plan/` | Static checks; add `--trial` for a watched run against scratch output |

```bash
# 1. What can move? (read-only EMR calls)
python3 emr_migrate.py assess --cluster-id j-ABC123
python3 emr_migrate.py fleet --live --output fleet.md

# 2. Translate one cluster; read plan/REVIEW.md before going further
python3 emr_migrate.py translate --cluster-id j-ABC123 --output-dir plan/ \
    --event-log-recommendations recommendations_cost.json   # optional: measured sizing

# 3. Check the plan, then run it once against scratch output
python3 emr_migrate.py validate --plan-dir plan/
python3 emr_migrate.py validate --plan-dir plan/ --trial \
    --application-role arn:aws:iam::123456789012:role/EMRServerlessJobRole \
    --output-prefix-map s3://prod-bucket/=s3://scratch-bucket/trial/ \
    --cluster-file cluster.json        # compare with the EC2 step durations

# 4. Remove the trial application when done
python3 emr_migrate.py validate --plan-dir plan/ --revert
```

**Review report.** Every Spark property from `spark-defaults` and the step's `spark-submit` lands in one of four groups:

- **Will change**: the Serverless equivalent, for example 5 executor cores become 8, heap fitted to the worker memory range, `spark.blacklist.*` renamed to `spark.excludeOnFailure.*`.
- **Needs your decision**: left out of the plan rather than dropped silently, for example listeners whose jar must ship with the job, HDFS or local paths, Thrift metastores, custom Python environments.
- **Dropped**: YARN, external shuffle service, event-log and history-server settings, and EC2 install classpaths, each with the reason.
- **Carried over**: everything else, unchanged.

When Fine Tuner recommendations for the same steps are given, measured worker shape, executor counts and partitions replace the static translation, and the report marks those values as measured.

**What assess flags.** Releases before 6.6, applications with no Serverless equivalent (HBase, Presto, Flink), custom AMIs and bootstrap actions (custom image needed), Kerberos (a cluster-dedicated KDC from the Lake Formation integration is flagged as needing attention, enterprise Kerberos as not ready), GPU instances, Thrift metastores (network configuration needed), and step types that cannot run on Serverless (shell scripts, S3DistCp, Hadoop streaming).

**Trial safety.** `--trial` refuses to run without at least one `--output-prefix-map`, skips any job whose arguments do not match the map, tags the trial application `migration-trial=true`, and `--revert` deletes only an application with that tag.

---

## Design Principles

**Stability over speed.** The T-shirt sizer prioritizes job completion — configs are intentionally generous. The Fine Tuner balances precision with safety, using measured metrics to right-size without over-provisioning.

**AQE handles the rest.** Shuffle partitions are set using a wave-based formula: `waves × executor-estimate × cores` (min 1000, max 10000), where the executor estimate is derived from input size, target duration, and shuffle volume. General uses 1 wave; Optimized and IO-Optimized use 2 waves. Adaptive Query Execution coalesces unused partitions at runtime.

**Dynamic allocation scales down.** EMR Serverless releases idle executors automatically. Instead of a static `maxExecutors` ceiling (which forces you to guess an absolute number at cold start), the T-shirt sizer uses dynamic allocation *rate controls* — `executorAllocationRatio=0.5` and `sustainedSchedulerBacklogTimeout=15s`. These throttle how fast the job requests new executors without capping the maximum, so a job that genuinely needs more executors still gets them, but short stages don't over-provision. On TPC-DS at 3 TB this cut cost ~42% versus platform defaults and reduced run-to-run cost variance (median CV 27% → 21%). (XS micro-jobs and Iceberg-Maintenance keep an explicit `maxExecutors`, since their sizing is bounded by design.)

### Config Matrix

Worker type (cores/memory) is fixed by size + sub-category. `partitions` and `disk` are dynamically computed for Optimized/IO-Optimized. General, Optimized, and IO-Optimized use dynamic allocation rate controls (`executorAllocationRatio=0.5`, `sustainedSchedulerBacklogTimeout=15s`) instead of a static `maxExecutors`; XS and Iceberg-Maintenance keep an explicit `maxExecutors` because their sizing is bounded by design.

| Size | Sub-category | Cores | Memory | Executor scaling | Partitions | Disk |
|------|-------------|-------|--------|------------------|-----------|------|
| XS | General | 1 | 2G | maxExec=3 | 20 | — |
| S | General | 4 | 27G | DRA rate controls | 1000 | 200G |
| S | Optimized | 4 | 27G | DRA rate controls | 2 × f(input) × cores | f(shuffle) |
| S | IO-Optimized | 4 | 27G | DRA rate controls | 2 × f(input) × cores | f(shuffle) |
| M | General | 8 | 54G | DRA rate controls | 1000 | 200G |
| M | Optimized | 8 | 54G | DRA rate controls | 2 × f(input) × cores | f(shuffle) |
| M | IO-Optimized | 4 | 27G | DRA rate controls | 2 × f(input) × cores | f(shuffle) |
| L | General | 8 | 54G | DRA rate controls | 1000 | 200G |
| L | Optimized | 8 | 54G | DRA rate controls | 2 × f(input) × cores | f(shuffle) |
| L | IO-Optimized | 4 | 27G | DRA rate controls | 2 × f(input) × cores | f(shuffle) |
| XL | General | 16 | 108G | DRA rate controls | 2000 | 200G |
| XL | Optimized | 16 | 108G | DRA rate controls | 2 × f(input) × cores | f(shuffle) |
| XL | IO-Optimized | 8 | 54G | DRA rate controls | 2 × f(input) × cores | f(shuffle) |

- `f(input)` — internal executor estimate derived from target duration, shuffle volume, and throughput constraints; used to size partitions and disk (partitions min 1000, max 10000)
- `f(shuffle)` — disk per executor: `shuffle_gb / f(input) × 1.5` (min 200G, max 2000G)

---

## Benchmark Results

Evaluated on the full TPC-DS suite at 3 TB scale, 95 queries, three iterations per configuration, EMR Serverless release emr-7.13.0, on a clean application with no pre-initialized capacity. Each query ran as its own job; cost is computed from `billedResourceUtilization` at list rates. Comparisons are against **true platform defaults** (unbounded dynamic allocation, default worker/disk).

The workflow delivers large cost savings at neutral runtime:

| Configuration | Input needed | Runtime | Cost | Cost vs defaults | Regressions |
|--------------|-------------|---------|------|-----------------:|:-----------:|
| Platform defaults | Nothing | 228 min | $41.97 | — | — |
| T-shirt General (`--size L`, Balanced DRA) | Data size | 236 min | $14.61 | −65% | 2/95 |
| Fine Tuner (cost-optimized) | One event log | 238 min | $10.36 | −75% | 0/95 |

The Fine Tuner produced zero cost regressions across all 95 queries. Runtime stays flat — the savings come from eliminating over-provisioned, idle executor time, not from running slower. Cost variance (run-to-run predictability) also improves sharply: the median coefficient of variation across queries falls from 36% (true defaults) to 9% with the Balanced DRA T-shirt configuration — roughly 4× more predictable billing.

A separate performance-optimized run of the full suite, generated from the same event logs, ran **9% faster than platform defaults while still cutting cost 62%** — the right profile for latency-sensitive jobs. Cost-optimized minimizes spend at neutral runtime; performance-optimized minimizes wall-clock time.

---

## Scripts Reference

| Script | Purpose |
|--------|---------|
| `emr_s_tshirt_size.py` | T-shirt sizing — quick configs from size + sub-category |
| `emr_s_fine_tuner.py` | Fine tuning — precise configs from event log analysis |
| `python_extractor.py` | Extract metrics from event logs (pure Python, runs anywhere) |
| `spark_extractor.py` | Extract metrics from event logs (PySpark, runs on EMR) |
| `pipeline_wrapper.py` | End-to-end: extract, recommend, format |
| `format_to_job_config.py` | Convert recommendations to `sparkSubmitParameters` |
| `lambda_orchestrator.py` | Lambda function for parallel extraction at scale |
| `emr_s_app_consolidator.py` | Roll up per-job recommendations into EMR Serverless application settings (maximumCapacity, pre-initialized capacity) |
| `emr_migrate.py` | EMR on EC2 to Serverless: assess, translate with a review report, fleet readiness, validate with an optional trial run |
| `write_to_iceberg.py` | Persist recommendations to Iceberg table |

---

## Prerequisites

- Python 3.7 or later
- `pip install boto3 zstandard pandas`
- For Spark-based extraction: an EMR cluster or EMR Serverless application
- For Iceberg writes: Glue Catalog access and Iceberg Spark runtime JAR

## License

MIT-0. See LICENSE.
