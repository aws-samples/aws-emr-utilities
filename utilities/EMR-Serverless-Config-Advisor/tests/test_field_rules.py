#!/usr/bin/env python3
"""Unit tests for the field-learned sizing rules (EC2 -> Serverless
migrations, 2026-09/10): fetch-bound partition ceiling, spill-free partition
ceiling, proven shuffle-serving shape, serverless-storage eligibility and the
driver-only-tail shuffle-tracking timeout.

Synthetic extractions shaped after the measured runs; no customer data.

Usage: python3 tests/test_field_rules.py
Exit codes: 0 = pass, 1 = failure.
"""
import contextlib
import io
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import emr_s_fine_tuner as ft  # noqa: E402

ft.log.setLevel(40)

FAILURES = []


def check(name, cond, detail=""):
    status = "PASS" if cond else "FAIL"
    print(f"  [{status}] {name} {detail}")
    if not cond:
        FAILURES.append(name)


def stage(sid, tasks, read_gb=0.0, write_gb=0.0, task_sec=1000.0, fetch_sec=None,
          blocks=None, parents=None, dur=600):
    s = {"stage_id": sid, "num_tasks": tasks, "shuffle_read_gb": read_gb,
         "shuffle_write_gb": write_gb, "total_task_time_sec": task_sec,
         "duration_sec": dur, "input_gb": 0, "mem_spill_gb": 0, "disk_spill_gb": 0}
    if fetch_sec is not None:
        s["shuffle_fetch_wait_sec"] = fetch_sec
    if blocks is not None:
        s["shuffle_blocks_fetched"] = blocks
    if parents is not None:
        s["parent_ids"] = parents
    return s


def blocks_for(read_gb, kb):
    return int(read_gb * 1024 * 1024 / kb)


def extraction(cores=16, mem="80G", parts=1000, shuffle_read=2750.0, shuffle_write=1930.0,
               fetch_pct=7.8, idle=17.7, spill=0.0, execs=96, task_activity=None, stages=None):
    data = {
        "application_info": {"app_id": "app-synthetic", "application_name": "synthetic",
                             "total_run_duration_hours": 0.5},
        "io_summary": {"application_level": {
            "total_input_gb": 870.0, "total_output_gb": 5.0,
            "total_shuffle_read_gb": shuffle_read, "total_shuffle_write_gb": shuffle_write,
            "total_input_bytes": int(870.0 * 1024 ** 3),
            "total_shuffle_read_bytes": int(shuffle_read * 1024 ** 3),
            "total_shuffle_write_bytes": int(shuffle_write * 1024 ** 3),
            "shuffle_fetch_wait_percent": fetch_pct}},
        "executor_summary": {
            "avg_memory_utilization_percent": 63.0, "avg_cpu_utilization_percent": 78.0,
            "idle_core_percentage": idle, "total_executors": execs,
            "total_task_execution_hours": execs * cores * 0.5 * 0.8,
            "max_peak_memory_gb": 62.0, "max_memory_utilization_percent": 78.0},
        "spill_summary": {"total_memory_spilled_gb": spill, "total_disk_spilled_gb": spill / 4},
        "task_summary": {"total_tasks": 20000},
        "shuffle_data_summary": {"max_stage_shuffle_write_gb": shuffle_write * 0.65},
        "spark_config": {"spark.executor.cores": str(cores), "spark.executor.memory": mem,
                         "spark.sql.shuffle.partitions": str(parts),
                         "spark.dynamicAllocation.maxExecutors": str(execs)},
        "stage_summary": {"stages": stages if stages is not None else [
            stage(1, 12000, write_gb=shuffle_write, task_sec=40000),
            stage(2, parts, read_gb=shuffle_read, task_sec=50000, fetch_sec=3900,
                  blocks=blocks_for(shuffle_read, 4000), parents=[1]),
        ]},
    }
    if task_activity is not None:
        data["task_activity"] = task_activity
    return data


def recommend(data, serverless_storage=False):
    with tempfile.TemporaryDirectory() as td:
        os.makedirs(os.path.join(td, "task_stage_summary"))
        with open(os.path.join(td, "task_stage_summary", "app.json"), "w") as f:
            json.dump(data, f)
        with contextlib.redirect_stdout(io.StringIO()):
            cost, perf = ft.generate_dual_recommendations(td, serverless_storage=serverless_storage)
    return cost[0], perf[0]


def main():
    print("Block-size bounds")
    # 4-branch union: each reducer reads one branch's maps, so maps x reducers
    # undercounts the block 16x; blocks fetched gives the real size.
    st = [stage(10 + i, 19200, write_gb=2900) for i in range(4)]
    st.append(stage(20, 8000, read_gb=11450, task_sec=100000, fetch_sec=78000,
                    blocks=blocks_for(11450, 78), parents=[10, 11, 12, 13]))
    b = [x for x in ft._reduce_stage_blocks(st) if x["stage_id"] == 20][0]
    check("union_low_bound", round(b["block_kb_low"], 1) == 19.5, f"(low={b['block_kb_low']:.1f})")
    check("union_high_bound", abs(b["block_kb_high"] - 78) < 0.1, f"(high={b['block_kb_high']:.1f})")
    check("old_extraction_dormant", ft._reduce_stage_blocks([stage(1, 100, read_gb=500)]) == [])

    print("Fetch-bound partition ceiling")
    c = ft._fetch_bound_partition_ceiling(st, 2000)
    check("ceiling_from_dominant_stage", c == 1950, f"(ceiling={c})")
    # A many-map scan with tiny blocks but little of the fetch-wait must not bind
    st2 = st + [stage(30, 1000, read_gb=330, task_sec=10000, fetch_sec=6000,
                      blocks=blocks_for(330, 4), parents=[])]
    c2 = ft._fetch_bound_partition_ceiling(st2, 2000)
    check("minor_stage_ignored", c2 == 1950, f"(ceiling={c2})")
    st3 = [dict(s) for s in st]
    st3[-1]["shuffle_fetch_wait_sec"] = 20000  # 20% of task time
    check("not_fetch_bound_none", ft._fetch_bound_partition_ceiling(st3, 2000) is None)
    check("no_source_partitions_none", ft._fetch_bound_partition_ceiling(st, 0) is None)

    print("Driver-only tail timeout")
    check("tail_floor_300", ft._tail_shuffle_tracking_timeout(
        {"driver_only_tail_sec": 820, "max_idle_gap_sec": 20}) == 300)
    check("tail_from_gap", ft._tail_shuffle_tracking_timeout(
        {"driver_only_tail_sec": 1500, "max_idle_gap_sec": 200}) == 600)
    check("tail_cap_900", ft._tail_shuffle_tracking_timeout(
        {"driver_only_tail_sec": 4000, "max_idle_gap_sec": 700}) == 900)
    check("short_tail_none", ft._tail_shuffle_tracking_timeout(
        {"driver_only_tail_sec": 400, "max_idle_gap_sec": 20}) is None)
    check("absent_none", ft._tail_shuffle_tracking_timeout(None) is None)

    print("End to end")
    cost, perf = recommend(extraction())
    w, cfg = cost["worker"], cost["spark_configs"]
    check("proven_shape_kept", (w["vcpu"], w["memory_gb"]) == (16, 80), f"({w['vcpu']}c/{w['memory_gb']}g)")
    check("spill_free_partitions_capped", cfg["spark.sql.shuffle.partitions"] == "1000",
          f"(partitions={cfg['spark.sql.shuffle.partitions']})")
    check("notes_present", {"proven_shuffle_serving_shape", "spill_free_partition_ceiling"}
          <= {n["type"] for n in cost.get("bottleneck_warnings", [])})

    cost, _ = recommend(extraction(fetch_pct=30.0))
    check("unhealthy_source_not_kept", cost["worker"]["vcpu"] != 16 or cost["worker"]["memory_gb"] != 80,
          f"({cost['worker']['vcpu']}c/{cost['worker']['memory_gb']}g)")

    cost, _ = recommend(extraction(spill=900.0))
    check("spilling_source_not_kept", cost["worker"]["memory_gb"] != 80,
          f"({cost['worker']['vcpu']}c/{cost['worker']['memory_gb']}g)")

    many_tasks = extraction()
    many_tasks["task_summary"]["total_tasks"] = 200_000  # makes the tuner size a driver disk
    cost, _ = recommend(many_tasks)
    check("driver_disk_sized_without_ss", "spark.emr-serverless.driver.disk" in cost["spark_configs"])
    cost, _ = recommend(many_tasks, serverless_storage=True)
    cfg = cost["spark_configs"]
    check("ss_enabled_under_cumulative_cap", cfg.get("spark.aws.serverlessStorage.enabled") == "true")
    check("ss_strips_all_disk_keys", not any(k.startswith("spark.emr-serverless.") and "disk" in k for k in cfg),
          f"({[k for k in cfg if 'disk' in k]})")

    cost, _ = recommend(extraction(shuffle_write=4500.0), serverless_storage=True)
    check("ss_refused_over_cumulative_cap",
          cost["spark_configs"].get("spark.aws.serverlessStorage.enabled") != "true")
    big_maps = extraction()
    big_maps["stage_summary"]["stages"][0]["num_tasks"] = 600_000
    cost, _ = recommend(big_maps, serverless_storage=True)
    check("ss_refused_over_map_task_limit",
          cost["spark_configs"].get("spark.aws.serverlessStorage.enabled") != "true")

    tail = {"driver_only_tail_sec": 820, "max_idle_gap_sec": 20}
    cost, _ = recommend(extraction(task_activity=tail))
    check("tail_timeout_set", cost["spark_configs"].get(
        "spark.dynamicAllocation.shuffleTracking.timeout") == "300s")
    cost, _ = recommend(extraction(task_activity=tail), serverless_storage=True)
    check("tail_timeout_skipped_on_ss",
          "spark.dynamicAllocation.shuffleTracking.timeout" not in cost["spark_configs"])

    print()
    if FAILURES:
        print(f"{len(FAILURES)} FAILURES: {FAILURES}")
        return 1
    print("All field-rule tests passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
