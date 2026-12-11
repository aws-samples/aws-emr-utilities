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
import python_extractor as pe  # noqa: E402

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

    many_tasks = extraction(shuffle_write=900.0)
    many_tasks["task_summary"]["total_tasks"] = 200_000  # makes the tuner size a driver disk
    cost, _ = recommend(many_tasks)
    check("driver_disk_sized_without_ss", "spark.emr-serverless.driver.disk" in cost["spark_configs"])
    cost, _ = recommend(many_tasks, serverless_storage=True)
    cfg = cost["spark_configs"]
    check("ss_enabled_under_job_footprint_cap", cfg.get("spark.aws.serverlessStorage.enabled") == "true")
    check("ss_strips_all_disk_keys", not any(k.startswith("spark.emr-serverless.") and "disk" in k for k in cfg),
          f"({[k for k in cfg if 'disk' in k]})")

    cost, _ = recommend(extraction(shuffle_write=1100.0), serverless_storage=True)
    check("ss_refused_over_job_footprint_cap",
          cost["spark_configs"].get("spark.aws.serverlessStorage.enabled") != "true")
    big_maps = extraction()
    big_maps["stage_summary"]["stages"][0]["num_tasks"] = 600_000
    cost, _ = recommend(big_maps, serverless_storage=True)
    check("ss_refused_over_map_task_limit",
          cost["spark_configs"].get("spark.aws.serverlessStorage.enabled") != "true")

    print("Huge map count")

    def huge_maps(maps, write_gb=400.0, spill=2000.0, parts=200):
        # Scan with `maps` tasks writing one shuffle that a 2000-task join reads
        st_ = [stage(1, maps, write_gb=write_gb, task_sec=320000),
               stage(2, 2000, read_gb=1939.0, task_sec=260000, fetch_sec=245000,
                     blocks=blocks_for(1939.0, 5), parents=[1])]
        return extraction(cores=8, mem="54G", parts=parts, shuffle_read=1939.0, shuffle_write=write_gb,
                          fetch_pct=45.0, idle=10.0, spill=spill, execs=80, stages=st_)

    notes = lambda rec: {n["type"]: n for n in rec.get("bottleneck_warnings", [])}
    cost, _ = recommend(huge_maps(230_400))
    n = notes(cost).get("huge_map_count_small_blocks")
    check("huge_maps_warned", n is not None and n["severity"] == "HIGH")
    check("huge_maps_recommends_ss", n is not None and n["recommendation"] == "spark.aws.serverlessStorage.enabled=true")
    check("huge_maps_ss_stays_opt_in", cost["spark_configs"].get("spark.aws.serverlessStorage.enabled") != "true")
    cost, _ = recommend(huge_maps(12_000))
    check("normal_maps_not_warned", "huge_map_count_small_blocks" not in notes(cost))

    cost, _ = recommend(huge_maps(230_400), serverless_storage=True)
    cfg = cost["spark_configs"]
    check("ss_allowed_when_spill_from_partitions", cfg.get("spark.aws.serverlessStorage.enabled") == "true",
          f"(partitions={cfg.get('spark.sql.shuffle.partitions')})")
    check("ss_allowed_strips_disk", not any(k.startswith("spark.emr-serverless.") and "disk" in k for k in cfg))
    cost, _ = recommend(huge_maps(12_000), serverless_storage=True)
    check("ss_still_refused_on_spill_normal_maps",
          cost["spark_configs"].get("spark.aws.serverlessStorage.enabled") != "true")
    # Disk spill counts toward the 1 TB per-job-run footprint with shuffle written.
    cost, _ = recommend(huge_maps(230_400, write_gb=900.0, spill=2000.0), serverless_storage=True)
    check("ss_footprint_counts_disk_spill", cost["spark_configs"].get("spark.aws.serverlessStorage.enabled") != "true")
    cost, _ = recommend(huge_maps(230_400, write_gb=1921.0), serverless_storage=True)
    n = notes(cost).get("huge_map_count_small_blocks")
    check("over_1tb_recommends_fewer_maps", n is not None and n["recommendation"] == "reduce map-side task count")
    cost, _ = recommend(huge_maps(230_400, write_gb=6000.0), serverless_storage=True)
    n = notes(cost).get("huge_map_count_small_blocks")
    check("over_ss_cap_recommends_fewer_maps", n is not None and n["recommendation"] == "reduce map-side task count")
    check("over_ss_cap_not_enabled", cost["spark_configs"].get("spark.aws.serverlessStorage.enabled") != "true")

    print("Disk cache")
    GB = 1024 ** 3

    def blk(bid, disk_gb):
        return {"Block ID": bid, "Status": {"Disk Size": int(disk_gb * GB), "Memory Size": 0}}

    evs = [
        {"Event": "SparkListenerTaskEnd", "Task Metrics": {"Updated Blocks": [blk("rdd_1_0", 100), blk("rdd_1_1", 100)]}},
        {"Event": "SparkListenerTaskEnd", "Task Metrics": {"Updated Blocks": [blk("rdd_2_0", 50), blk("broadcast_3", 999)]}},
        {"Event": "SparkListenerUnpersistRDD", "RDD ID": 1},
        {"Event": "SparkListenerTaskEnd", "Task Metrics": {"Updated Blocks": [blk("rdd_2_0", 70)]}},
        {"Event": "SparkListenerTaskEnd", "Task Metrics": {}},
    ]
    dc = pe.extract_disk_cache_metrics(evs)
    check("disk_cache_written_counts_increases", dc["disk_cache_written_gb"] == 270.0, f"({dc})")
    check("disk_cache_peak_before_unpersist", dc["peak_disk_cache_gb"] == 250.0, f"({dc})")
    check("disk_cache_ignores_non_rdd_blocks", pe.extract_disk_cache_metrics(
        [{"Event": "SparkListenerTaskEnd", "Task Metrics": {"Updated Blocks": [blk("broadcast_1", 500)]}}]
    )["disk_cache_written_gb"] == 0)

    cached = extraction(shuffle_write=500.0)
    cost, _ = recommend(cached, serverless_storage=True)
    check("ss_ok_without_cache", cost["spark_configs"].get("spark.aws.serverlessStorage.enabled") == "true")
    cached["disk_cache"] = {"disk_cache_written_gb": 600.0}
    cost, _ = recommend(cached, serverless_storage=True)
    check("ss_footprint_counts_disk_cache",
          cost["spark_configs"].get("spark.aws.serverlessStorage.enabled") != "true")

    print("Serverless storage eligibility, fetch tuning, release")
    notes = lambda rec: {n["type"]: n for n in rec.get("bottleneck_warnings", [])}
    ok = extraction(shuffle_write=500.0)
    cost, perf = recommend(ok, serverless_storage=True)
    check("release_recommended", cost.get("recommended_release") == "emr-7.14.0"
          and perf.get("recommended_release") == "emr-7.14.0"
          and "latest available" in cost.get("recommended_release_note", ""))
    check("ss_enabled_when_eligible", cost["spark_configs"].get("spark.aws.serverlessStorage.enabled") == "true")
    check("ss_initial_capacity_note", "serverless_storage_bypasses_initial_capacity" in notes(cost))

    long_run = extraction(shuffle_write=500.0)
    long_run["application_info"]["total_run_duration_hours"] = 30.0
    cost, _ = recommend(long_run, serverless_storage=True)
    check("ss_refused_over_24h", cost["spark_configs"].get("spark.aws.serverlessStorage.enabled") != "true")
    n = notes(cost).get("serverless_storage_not_eligible")
    check("ss_refused_over_24h_explained", n is not None and "24 h" in n["message"])

    streaming = extraction(shuffle_write=500.0)
    streaming["spark_config"]["spark.sql.streaming.checkpointLocation"] = "s3://b/ckpt"
    cost, _ = recommend(streaming, serverless_storage=True)
    check("ss_refused_streaming", cost["spark_configs"].get("spark.aws.serverlessStorage.enabled") != "true"
          and "serverless_storage_not_eligible" in notes(cost))
    check("ss_small_worker_blocked", ft._ss_ineligible_reasons({}, 1.0, 2) != []
          and ft._ss_ineligible_reasons({}, 1.0, 4) == [])

    cost, _ = recommend(extraction(fetch_pct=30.0))
    check("fetch_bound_raises_max_size_in_flight",
          cost["spark_configs"].get("spark.reducer.maxSizeInFlight") == "96m"
          and "fetch_batching_raised" in notes(cost), f"({cost['spark_configs'].get('spark.reducer.maxSizeInFlight')})")
    cost, _ = recommend(extraction(fetch_pct=5.0))
    check("not_fetch_bound_leaves_max_size_in_flight", "spark.reducer.maxSizeInFlight" not in cost["spark_configs"])

    print("Capacity clamp, fast start, failure exclusion, spill diagnosis, input splits")
    cost, perf = recommend(extraction())
    base_max = cost["worker"]["max_executors"]
    vcpu = cost["worker"]["vcpu"]
    small = extraction()
    with tempfile.TemporaryDirectory() as td:
        os.makedirs(os.path.join(td, "task_stage_summary"))
        with open(os.path.join(td, "task_stage_summary", "app.json"), "w") as f:
            json.dump(small, f)
        with contextlib.redirect_stdout(io.StringIO()):
            c2, p2 = ft.generate_dual_recommendations(td, application_max_vcpu=vcpu * 10)
        with contextlib.redirect_stdout(io.StringIO()):
            c3, _ = ft.generate_dual_recommendations(td, fast_start=True)
    c2, p2, c3 = c2[0], p2[0], c3[0]
    check("capacity_clamps_max_executors", base_max > 10 and c2["worker"]["max_executors"] == 10
          and c2["spark_configs"]["spark.dynamicAllocation.maxExecutors"] == "10"
          and p2["worker"]["max_executors"] == 10, f"(was {base_max}, now {c2['worker']['max_executors']})")
    check("capacity_clamp_explained", "application_max_capacity_clamp" in notes(c2))
    check("no_clamp_without_limit", cost["worker"]["max_executors"] == base_max
          and "application_max_capacity_clamp" not in notes(cost))
    cfg3 = c3["spark_configs"]
    check("fast_start_sets_start_and_scheduler", cfg3.get("spark.scheduler.minRegisteredResourcesRatio") == "0.25"
          and cfg3.get("spark.scheduler.maxRegisteredResourcesWaitingTime") == "10s"
          and cfg3["spark.dynamicAllocation.initialExecutors"] == cfg3["spark.dynamicAllocation.minExecutors"]
          and int(cfg3["spark.dynamicAllocation.initialExecutors"]) <= int(cfg3["spark.dynamicAllocation.maxExecutors"]))
    # Start is capped at 128 vCPU of workers unless the tuner's own minimum is already higher.
    lo = {"worker": {"vcpu": 8, "memory_gb": 54, "max_executors": 100, "min_executors": 2},
          "spark_configs": {"spark.dynamicAllocation.minExecutors": "2"}}
    ft._apply_fast_start(lo)
    check("fast_start_caps_start_at_128_vcpu", lo["spark_configs"]["spark.dynamicAllocation.initialExecutors"] == "16")
    lo2 = {"worker": {"vcpu": 8, "memory_gb": 54, "max_executors": 5, "min_executors": 2},
           "spark_configs": {"spark.dynamicAllocation.minExecutors": "2"}}
    ft._apply_fast_start(lo2)
    check("fast_start_never_exceeds_max", lo2["spark_configs"]["spark.dynamicAllocation.initialExecutors"] == "5")
    check("fast_start_off_by_default", "spark.scheduler.minRegisteredResourcesRatio" not in cost["spark_configs"])

    fs = pe.extract_failure_summary([
        {"Event": "SparkListenerTaskEnd", "Task End Reason": {"Reason": "FetchFailed", "Block Manager Address": {"Host": "h1"}},
         "Task Info": {"Host": "h2"}},
        {"Event": "SparkListenerTaskEnd", "Task End Reason": {"Reason": "ExecutorLostFailure"}, "Task Info": {"Host": "h1"}},
        {"Event": "SparkListenerTaskEnd", "Task End Reason": {"Reason": "ExceptionFailure"}, "Task Info": {"Host": "h1"}},
        {"Event": "SparkListenerTaskEnd", "Task End Reason": {"Reason": "Success"}, "Task Info": {"Host": "h9"}},
        {"Event": "SparkListenerTaskEnd", "Task End Reason": {"Reason": "TaskKilled"}, "Task Info": {"Host": "h9"}},
    ])
    check("failure_summary_counts", fs["failed_tasks"] == 3 and fs["fetch_failed"] == 1 and fs["executor_lost"] == 1
          and fs["top_failure_host_count"] == 3 and fs["top_failure_host_share"] == 1.0, f"({fs})")
    flaky = extraction()
    flaky["failure_summary"] = {"failed_tasks": 20, "fetch_failed": 12, "executor_lost": 5,
                                "top_failure_host_count": 15, "top_failure_host_share": 0.75}
    cost, _ = recommend(flaky)
    check("exclude_on_failure_on_concentrated_failures",
          cost["spark_configs"].get("spark.excludeOnFailure.enabled") == "true"
          and cost["spark_configs"].get("spark.excludeOnFailure.application.fetchFailure.enabled") == "true"
          and "exclude_on_failure" in notes(cost))
    flaky["failure_summary"]["top_failure_host_share"] = 0.2
    cost, _ = recommend(flaky)
    check("no_exclude_when_failures_spread", "spark.excludeOnFailure.enabled" not in cost["spark_configs"])
    cost, _ = recommend(extraction())
    check("no_exclude_without_failures", "spark.excludeOnFailure.enabled" not in cost["spark_configs"])

    w = {"vcpu": 8, "memory": 54}  # ~4 GB of task memory
    def spiller(**kw):
        d = stage(5, 1000)
        d.update(kw)
        return d
    types = lambda ns: [n["type"] for n in ns]
    check("spill_reduce_side", types(ft._spill_diagnosis(
        [spiller(shuffle_read_gb=3000.0, disk_spill_gb=400)], w)) == ["spill_reduce_side_partition_too_large"])
    check("spill_map_side", types(ft._spill_diagnosis(
        [spiller(input_gb=3000.0, disk_spill_gb=400)], w)) == ["spill_map_side_input_split_too_large"])
    check("spill_wide_rows", types(ft._spill_diagnosis(
        [spiller(shuffle_read_gb=10.0, input_gb=10.0, disk_spill_gb=400)], w)) == ["spill_wide_rows_or_join_build_side"])
    check("spill_none_when_small", ft._spill_diagnosis([spiller(shuffle_read_gb=3000.0, disk_spill_gb=0.2)], w) == [])
    check("spill_reports_largest_three", len(ft._spill_diagnosis(
        [spiller(stage_id=i, shuffle_read_gb=3000.0, disk_spill_gb=100 + i) for i in range(6)], w)) == 3)

    scan = huge_maps(230_400)
    scan["stage_summary"]["stages"][0]["input_gb"] = 800.0
    cost, _ = recommend(scan)
    check("huge_map_scan_raises_input_split", cost["spark_configs"].get("spark.sql.files.maxPartitionBytes") == "512m"
          and "huge_map_count_bigger_input_splits" in notes(cost),
          f"({cost['spark_configs'].get('spark.sql.files.maxPartitionBytes')})")
    cost, _ = recommend(huge_maps(230_400))
    check("huge_map_non_scan_leaves_input_split",
          "huge_map_count_bigger_input_splits" not in notes(cost))
    check("size_to_bytes", ft._size_to_bytes("512m") == 512 * 1024 ** 2 and ft._size_to_bytes("1g") == 1024 ** 3
          and ft._size_to_bytes("134217728") == 134217728 and ft._size_to_bytes("x") == 0)

    print("Data prefetch and huge pages")
    cost, perf = recommend(extraction())
    for label, rec in (("cost", cost), ("perf", perf)):
        c = rec["spark_configs"]
        check(f"prefetch_confs_{label}", c.get("spark.sql.dataprefetch.enabled") == "true"
              and c.get("spark.sql.dataprefetch.filescan.parallelizeChunkDownloads") == "true"
              and c.get("spark.sql.dataprefetch.filescan.checkInstanceType") == "false")
        check(f"huge_pages_{label}", c.get("spark.executor.extraJavaOptions") == "-XX:+UseTransparentHugePages")
    check("prefetch_note", "data_prefetch_and_huge_pages" in notes(cost))
    ss_cost, _ = recommend(extraction(shuffle_write=500.0), serverless_storage=True)
    check("prefetch_kept_with_ss", ss_cost["spark_configs"].get("spark.sql.dataprefetch.enabled") == "true")

    print("Task-demand bound, serving-load note, capacity review")
    st = lambda i, tasks, parents=None: {"stage_id": i, "num_tasks": tasks, "parent_ids": parents or []}
    # Two independent 1000-task stages run together (depth 1); the 300-task child depends on both.
    dag = [st(1, 1000), st(2, 1000), st(3, 300, [1, 2])]
    check("peak_demand_sums_same_depth", ft._peak_task_demand(dag) == 2000, f"({ft._peak_task_demand(dag)})")
    check("peak_demand_chain_uses_widest", ft._peak_task_demand([st(1, 500), st(2, 800, [1]), st(3, 100, [2])]) == 800)
    check("peak_demand_unknown_is_zero", ft._peak_task_demand([]) == 0 and ft._peak_task_demand(None) == 0)
    check("peak_demand_survives_cycle", ft._peak_task_demand([st(1, 5, [2]), st(2, 7, [1])]) > 0)
    check("bound_lowers_over_provisioned", ft._bound_by_task_demand(500, 100, 8, dag) == (250, 100, True))
    check("bound_keeps_min_below_max", ft._bound_by_task_demand(500, 400, 8, dag) == (250, 250, True))
    check("bound_leaves_fitting_alone", ft._bound_by_task_demand(200, 50, 8, dag) == (200, 50, False))
    check("bound_ignores_unknown_stages", ft._bound_by_task_demand(500, 100, 8, []) == (500, 100, False))
    check("bound_never_below_three", ft._bound_by_task_demand(50, 10, 8, [st(1, 4)]) == (3, 3, True))

    big16 = {"vcpu": 16, "memory": 108}
    note = ft._serving_load_note(big16, 20, 900.0, 8, False)
    check("serving_note_when_16c_serves_too_much", note is not None and note["type"] == "shuffle_serving_load_layout"
          and "40 executors" in note["message"], f"({note and note['message'][:60]})")
    check("serving_note_off_under_limit", ft._serving_load_note(big16, 100, 900.0, 8, False) is None)
    check("serving_note_off_for_8c", ft._serving_load_note({"vcpu": 8, "memory": 54}, 2, 900.0, 4, False) is None)
    check("serving_note_off_when_source_16c", ft._serving_load_note(big16, 20, 900.0, 16, False) is None)
    check("serving_note_off_when_proven", ft._serving_load_note(big16, 20, 900.0, 8, True) is None)

    check("capacity_review_over_threshold", ft._capacity_review_note(8001, 8)["type"] == "application_capacity_review"
          and "8001 vCPU" in ft._capacity_review_note(8001, 8)["message"])
    check("capacity_review_at_threshold_silent", ft._capacity_review_note(8000, 8) is None)
    cost, _ = recommend(extraction())
    check("no_capacity_review_normally", "application_capacity_review" not in notes(cost))

    tail = {"driver_only_tail_sec": 820, "max_idle_gap_sec": 20}
    cost, _ = recommend(extraction(task_activity=tail))
    check("tail_timeout_set", cost["spark_configs"].get(
        "spark.dynamicAllocation.shuffleTracking.timeout") == "300s")
    cost, _ = recommend(extraction(task_activity=tail, shuffle_write=900.0), serverless_storage=True)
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
