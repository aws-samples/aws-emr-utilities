#!/usr/bin/env python3
"""Unit tests for emr_migrate.py (EMR on EC2 -> EMR Serverless).

Synthetic cluster dumps only; no AWS calls.

Usage: python3 tests/test_migrate.py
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

import emr_migrate as m  # noqa: E402

FAILURES = []


def check(name, cond, detail=""):
    print(f"  [{'PASS' if cond else 'FAIL'}] {name} {detail}")
    if not cond:
        FAILURES.append(name)


def spark_step(sid, args, name=None):
    return {"Id": sid, "Name": name or sid,
            "Config": {"Jar": "command-runner.jar", "Args": args},
            "Status": {"State": "COMPLETED", "Timeline": {
                "StartDateTime": "2026-10-01T00:00:00+00:00", "EndDateTime": "2026-10-01T00:10:00+00:00"}}}


def cluster(**kw):
    c = {
        "Id": "j-TEST", "Name": "nightly-etl", "ReleaseLabel": "emr-6.10.0",
        "Applications": [{"Name": "Spark"}, {"Name": "Hadoop"}, {"Name": "Livy"}],
        "LogUri": "s3n://logs-bucket/emr/",
        "Ec2InstanceAttributes": {"Ec2SubnetId": "subnet-1", "EmrManagedSlaveSecurityGroup": "sg-1"},
        "Configurations": [{"Classification": "spark-defaults", "Properties": {
            "spark.executor.memory": "40g", "spark.executor.cores": "5",
            "spark.yarn.executor.memoryOverhead": "4096", "spark.shuffle.service.enabled": "true",
            "spark.sql.adaptive.enabled": "true", "spark.dynamicAllocation.enabled": "true"}}],
    }
    c.update(kw)
    good = spark_step("s-GOOD", ["spark-submit", "--deploy-mode", "cluster", "--master", "yarn",
                                 "--class", "com.example.Etl", "--conf", "spark.executor.instances=50",
                                 "--conf", "spark.extraListeners=com.example.Listener",
                                 "--conf", "spark.blacklist.enabled=true",
                                 "s3://code/etl.jar", "--out", "s3://prod/out/", "--date", "2026-10-01"], "etl")
    return {"Cluster": c, "Steps": [good], "BootstrapActions": [],
            "InstanceGroups": [{"InstanceGroupType": "MASTER", "InstanceType": "m5.xlarge", "RunningInstanceCount": 1},
                               {"InstanceGroupType": "CORE", "InstanceType": "r5.4xlarge", "RunningInstanceCount": 10}]}


def levels(findings):
    return {(f.area, f.level) for f in findings}


def main():
    print("Spark property rules")
    c = m.classify_conf
    check("drop_yarn", c("spark.yarn.queue", "etl")[0] == m.DROP)
    check("drop_event_log_dir", c("spark.eventLog.dir", "hdfs:///logs")[0] == m.DROP)
    check("drop_shuffle_service", c("spark.shuffle.service.enabled", "true")[0] == m.DROP)
    check("drop_push_shuffle", c("spark.shuffle.push.enabled", "true")[0] == m.DROP)
    check("rename_blacklist", c("spark.blacklist.enabled", "true")[:2] == (m.TRANSLATE, "spark.excludeOnFailure.enabled"))
    check("decide_listener", c("spark.extraListeners", "x.Y")[0] == m.DECIDE)
    check("decide_hdfs_jars", c("spark.jars", "hdfs:///lib/a.jar")[0] == m.DECIDE)
    check("carry_s3_jars", c("spark.jars", "s3://b/a.jar,s3://b/c.jar")[0] == m.CARRY)
    check("drop_emr_classpath", c("spark.driver.extraClassPath", "/usr/lib/hadoop-lzo/lib/*:/usr/share/aws/emr/emrfs/lib/*")[0] == m.DROP)
    check("decide_custom_classpath", c("spark.driver.extraClassPath", "/opt/custom/*")[0] == m.DECIDE)
    check("decide_thrift_metastore", c("spark.hadoop.hive.metastore.uris", "thrift://h:9083")[0] == m.DECIDE)
    check("decide_kerberos", c("spark.kerberos.keytab", "/etc/k.keytab")[0] == m.DECIDE)
    check("instances_to_initial_with_dra", c("spark.executor.instances", "40",
          {"dynamic_allocation": True, "executor_cores": "5"})[:3] == (m.TRANSLATE, "spark.dynamicAllocation.initialExecutors", "25"))
    check("instances_rescaled_without_dra", c("spark.executor.instances", "40",
          {"dynamic_allocation": False, "executor_cores": "5"})[:3] == (m.TRANSLATE, "spark.executor.instances", "25"))
    check("carry_instances_without_dra", c("spark.executor.instances", "50",
          {"dynamic_allocation": False, "executor_cores": "4"})[0] == m.CARRY)
    check("cores_5_to_8", c("spark.executor.cores", "5")[:3] == (m.TRANSLATE, "spark.executor.cores", "8"))
    check("cores_4_carry", c("spark.executor.cores", "4")[0] == m.CARRY)
    check("cores_over_16_capped", c("spark.executor.cores", "24")[2] == "16")
    act, _, val, why = c("spark.executor.memory", "40g", {"executor_cores": "4"})
    check("memory_over_range_lowered", act == m.TRANSLATE and m._mem_gb(val) * 1.1 <= 30, f"({val}: {why})")
    check("memory_in_range_carry", c("spark.executor.memory", "24g", {"executor_cores": "4"})[0] == m.CARRY)
    check("memory_respects_explicit_overhead",
          m._mem_gb(c("spark.executor.memory", "28g", {"executor_cores": "4", "executor_overhead_gb": 6})[2]) == 24)
    check("drop_default_python", c("spark.pyspark.python", "/usr/bin/python3")[0] == m.DROP)
    check("decide_custom_python", c("spark.pyspark.python", "./venv/bin/python")[0] == m.DECIDE)
    check("carry_sql", c("spark.sql.shuffle.partitions", "2000")[0] == m.CARRY)

    print("spark-submit parsing")
    ps = m.parse_spark_submit(["spark-submit", "--class=com.A", "--executor-memory", "8g", "--conf",
                               "spark.x=1=2", "--verbose", "s3://b/app.jar", "a", "--flag"])
    check("parse_class_equals_form", ps["options"].get("--class") == "com.A")
    check("parse_flag_to_conf", ps["confs"].get("spark.executor.memory") == "8g")
    check("parse_conf_keeps_equals_in_value", ps["confs"].get("spark.x") == "1=2")
    check("parse_entry_and_args", ps["entry_point"] == "s3://b/app.jar" and ps["entry_args"] == ["a", "--flag"])
    check("parse_boolean_option", ps["options"].get("--verbose") is True)

    print("Step kinds")
    k = lambda args, jar="command-runner.jar": m.step_kind({"Config": {"Jar": jar, "Args": args}})
    check("kind_spark", k(["spark-submit", "s3://a"]) == "spark-submit")
    check("kind_hive", k(["hive-script", "--run-hive-script"]) == "hive")
    check("kind_distcp", k(["s3-dist-cp", "--src"]) == "s3-dist-cp")
    check("kind_script", k(["s3://b/x.sh"], "s3://region.elasticmapreduce/libs/script-runner/script-runner.jar") == "script")
    check("kind_custom_jar", k(["arg"], "s3://b/app.jar") == "custom-jar")

    print("Assess")
    a = m.assess_cluster(cluster())
    check("good_cluster_attention_only", a.level == m.ATTENTION, f"({a.level})")
    check("listener_flagged", any("extraListeners" in f.message for s in a.steps for f in s.findings))
    a = m.assess_cluster(cluster(ReleaseLabel="emr-5.36.0"))
    check("old_release_not_ready", ("release", m.NOT_READY) in levels(a.findings) and a.level == m.NOT_READY)
    a = m.assess_cluster(cluster(KerberosAttributes={"Realm": "X"}))
    check("kerberos_not_ready", ("security", m.NOT_READY) in levels(a.findings))
    a = m.assess_cluster(cluster(KerberosAttributes={"Realm": "EC2.INTERNAL"}))
    check("cluster_kdc_is_attention", ("security", m.ATTENTION) in levels(a.findings)
          and ("security", m.NOT_READY) not in levels(a.findings))
    check("release_8x_parsed", m._release_tuple("emr-spark-8.2.0") == (8, 2))
    check("target_keeps_newer_line", m.target_release("emr-spark-8.2.0") == "emr-spark-8.2.0")
    check("target_upgrades_older", m.target_release("emr-6.10.0") == m.RECOMMENDED_RELEASE)
    a = m.assess_cluster(cluster(ReleaseLabel="emr-spark-8.1.0"))
    check("release_8x_ready", ("release", m.READY) in levels(a.findings))
    a = m.assess_cluster(cluster(Applications=[{"Name": "Spark"}, {"Name": "HBase"}, {"Name": "Presto"}]))
    check("other_apps_attention", ("applications", m.ATTENTION) in levels(a.findings))
    a = m.assess_cluster(cluster(Applications=[{"Name": "HBase"}]))
    check("only_other_apps_not_ready", ("applications", m.NOT_READY) in levels(a.findings))
    d = cluster(CustomAmiId="ami-123")
    d["BootstrapActions"] = [{"Name": "install-libs", "ScriptPath": "s3://b/bs.sh"}]
    a = m.assess_cluster(d)
    check("ami_and_bootstrap_attention", {("image", m.ATTENTION), ("bootstrap", m.ATTENTION)} <= levels(a.findings))
    d = cluster()
    d["Steps"].append(spark_step("s-HDFS", ["spark-submit", "hdfs:///apps/job.py"]))
    d["Steps"].append({"Id": "s-CP", "Name": "copy", "Config": {"Jar": "command-runner.jar", "Args": ["s3-dist-cp"]}})
    a = m.assess_cluster(d)
    check("hdfs_entry_not_ready", a.steps[1].level == m.NOT_READY)
    check("distcp_not_ready", a.steps[2].level == m.NOT_READY and a.level == m.NOT_READY)
    check("counts", a.counts() == {m.READY: 0, m.ATTENTION: 1, m.NOT_READY: 2}, f"({a.counts()})")
    d = cluster()
    d["Cluster"]["Configurations"].append({"Classification": "hive-site", "Properties": {"hive.metastore.uris": "thrift://h:9083"}})
    a = m.assess_cluster(d)
    check("thrift_metastore_network", ("network", m.ATTENTION) in levels(a.findings))
    d = cluster()
    d["InstanceGroups"][1]["InstanceType"] = "g5.4xlarge"
    check("gpu_not_ready", ("compute", m.NOT_READY) in levels(m.assess_cluster(d).findings))
    d = cluster()
    d["Steps"] = None
    d["BootstrapActions"] = None
    a = m.assess_cluster(d)
    check("unknown_inputs_not_assumed_empty", {("steps", m.ATTENTION), ("bootstrap", m.ATTENTION)} <= levels(a.findings))

    print("Translate")
    plan = m.translate_cluster(cluster())
    job = plan["jobs"][0]
    dec = {d["key"]: d for d in job["decisions"]}
    check("app_release_recommended", plan["application"]["releaseLabel"] == m.RECOMMENDED_RELEASE)
    check("app_capacity_from_core_nodes", plan["application"]["maximumCapacity"]["cpu"] == "208 vCPU",
          f"({plan['application']['maximumCapacity']})")
    check("app_auto_stop", plan["application"]["autoStopConfiguration"]["enabled"] is True)
    check("no_network_without_need", "networkConfiguration" not in plan["application"])
    params = job["start_job_run"]["jobDriver"]["sparkSubmit"]["sparkSubmitParameters"]
    confs = m._params_to_confs(params)
    check("master_and_deploy_mode_dropped", dec["spark.master"]["action"] == m.DROP
          and dec["spark.submit.deployMode"]["action"] == m.DROP and "spark.master" not in confs)
    check("yarn_overhead_dropped", "spark.yarn.executor.memoryOverhead" not in confs)
    check("cores_translated", confs.get("spark.executor.cores") == "8")
    check("memory_fit_to_8c", m._mem_gb(confs["spark.executor.memory"]) * 1.1 <= 60)
    check("listener_left_out_for_review", dec["spark.extraListeners"]["action"] == m.DECIDE
          and "spark.extraListeners" not in confs)
    check("rename_applied", confs.get("spark.excludeOnFailure.enabled") == "true")
    check("class_passed", params.startswith("--class com.example.Etl"))
    check("entry_and_args_kept", job["start_job_run"]["jobDriver"]["sparkSubmit"]["entryPoint"] == "s3://code/etl.jar"
          and job["start_job_run"]["jobDriver"]["sparkSubmit"]["entryPointArguments"][1] == "s3://prod/out/")
    check("log_uri_normalised", job["start_job_run"]["configurationOverrides"]["monitoringConfiguration"]
          ["s3MonitoringConfiguration"]["logUri"] == "s3://logs-bucket/emr/serverless/")
    d = cluster()
    d["Cluster"]["Configurations"].append({"Classification": "hive-site", "Properties": {"hive.metastore.uris": "thrift://h:9083"}})
    check("network_config_from_cluster", m.translate_cluster(d)["application"].get("networkConfiguration")
          == {"subnetIds": ["subnet-1"], "securityGroupIds": ["sg-1"]})
    d = cluster()
    d["BootstrapActions"] = [{"Name": "libs"}]
    check("image_placeholder_when_bootstrap", "imageConfiguration" in m.translate_cluster(d)["application"])

    measured = {"etl": {"spark.executor.cores": "4", "spark.executor.memory": "27g",
                        "spark.dynamicAllocation.maxExecutors": "40", "spark.sql.shuffle.partitions": "1000"}}
    plan_m = m.translate_cluster(cluster(), measured)
    dm = {d["after_key"]: d for d in plan_m["jobs"][0]["decisions"]}
    check("measured_overrides_static", dm["spark.executor.cores"]["after"] == "4"
          and dm["spark.executor.cores"]["source"] == "measured")
    check("measured_adds_new_keys", dm["spark.dynamicAllocation.maxExecutors"]["source"] == "measured")
    check("measured_does_not_resurrect_dropped", "spark.master" not in m._params_to_confs(
        plan_m["jobs"][0]["start_job_run"]["jobDriver"]["sparkSubmit"]["sparkSubmitParameters"]))

    d = cluster()
    d["Steps"].append({"Id": "s-H", "Name": "hive", "Config": {"Jar": "command-runner.jar", "Args": ["hive-script"]}})
    check("non_spark_steps_skipped_with_reason", "skipped" in m.translate_cluster(d)["jobs"][1])

    print("Review report and plan files")
    md = m.render_review(plan)
    check("review_has_sections", all(s in md for s in ("Will change", "Needs your decision", "Dropped",
                                                        "Carried over unchanged", "StartJobRun request")))
    check("review_states_no_source_change", "Nothing in the EC2 cluster is changed" in md)
    with tempfile.TemporaryDirectory() as td:
        files = m.write_plan(plan, td)
        names = {os.path.relpath(f, td) for f in files}
        check("plan_files_written", {"plan.json", "application.json", "REVIEW.md", "jobs/s-GOOD.json"} <= names, f"({names})")

    print("Fleet")
    datas = [cluster(), cluster(ReleaseLabel="emr-5.30.0", Id="j-OLD", Name="legacy"),
             cluster(Id="j-K", Name="secure", KerberosAttributes={"Realm": "R"})]
    s = m.fleet_summary([m.assess_cluster(x) for x in datas])
    check("fleet_counts", s["clusters"] == 3 and s["clusters_by_level"][m.NOT_READY] == 2, f"({s['clusters_by_level']})")
    check("fleet_groups_same_blocker", any(b["clusters"] == 3 and "extraListeners" in b["finding"] or
                                           b["clusters"] == 3 for b in s["top_blockers"]), f"({s['top_blockers'][:3]})")
    check("fleet_markdown", "fleet readiness" in m.render_fleet(s))
    check("generic_strips_ids", m._generic("custom AMI ami-0abc12") == m._generic("custom AMI ami-99ffee"))

    print("Validate")
    ok = m.static_checks(plan)
    check("translated_plan_passes_hard_checks", not any(f.level == m.NOT_READY for f in ok), f"({[f.message for f in ok]})")
    check("undecided_reported", any(f.area == "review" for f in ok))
    bad = json.loads(json.dumps(plan))
    sj = bad["jobs"][0]["start_job_run"]["jobDriver"]["sparkSubmit"]
    sj["entryPoint"] = "hdfs:///x.jar"
    sj["sparkSubmitParameters"] += " --conf spark.eventLog.dir=s3://x --conf spark.executor.cores=6" \
                                   " --conf spark.emr-serverless.executor.disk=500G --conf spark.jars=hdfs:///a.jar"
    msgs = " | ".join(f.message for f in m.static_checks(bad))
    check("catches_non_s3_entry", "entry point is not an s3://" in msgs)
    check("catches_managed_key", "spark.eventLog.dir is managed" in msgs)
    check("catches_bad_cores", "executor cores 6" in msgs)
    check("catches_disk_range", "500 GB standard disk" in msgs)
    check("catches_non_s3_deps", "non-S3 dependencies" in msgs)
    bad2 = json.loads(json.dumps(plan))
    bad2["application"]["imageConfiguration"] = {"imageUri": "<placeholder>"}
    bad2["application"]["releaseLabel"] = "emr-6.2.0"
    msgs2 = " | ".join(f.message for f in m.static_checks(bad2))
    check("catches_placeholder_image_and_release", "placeholder" in msgs2 and "not an EMR Serverless release" in msgs2)
    big = json.loads(json.dumps(plan))
    big["jobs"][0]["start_job_run"]["jobDriver"]["sparkSubmit"]["sparkSubmitParameters"] += \
        " --conf spark.dynamicAllocation.maxExecutors=500"
    check("capacity_warning", any(f.area == "capacity" for f in m.static_checks(big)))

    args, n = m.remap_outputs(["--out", "s3://prod/out/", "--date", "x"], [("s3://prod/", "s3://scratch/t/")])
    check("remap_outputs", args[1] == "s3://scratch/t/out/" and n == 1)
    [p2], n2 = m.remap_outputs(["--conf spark.sql.catalog.c.warehouse=s3://prod/wh --conf a=b"],
                               [("s3://prod/", "s3://scratch/t/")])
    check("remap_reaches_properties", "s3://scratch/t/wh" in p2 and "s3://prod/" not in p2 and n2 == 1)
    rows = m.compare_with_baseline({"runs": [{"step": "etl", "step_id": "s-GOOD", "state": "SUCCESS", "duration_s": 540}]},
                                   cluster()["Steps"])
    check("baseline_comparison", rows[0]["ec2_duration_s"] == 600 and rows[0]["duration_change_pct"] == -10.0, f"({rows})")

    print("CLI")
    with tempfile.TemporaryDirectory() as td:
        cf = os.path.join(td, "c.json")
        json.dump(cluster(), open(cf, "w"))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            rc = m.main(["assess", "--cluster-file", cf])
        check("cli_assess", rc == 0 and "NEEDS_ATTENTION" in out.getvalue())
        with contextlib.redirect_stdout(io.StringIO()):
            rc = m.main(["translate", "--cluster-file", cf, "--output-dir", os.path.join(td, "plan")])
        check("cli_translate", rc == 0 and os.path.exists(os.path.join(td, "plan", "REVIEW.md")))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            rc = m.main(["validate", "--plan-dir", os.path.join(td, "plan")])
        check("cli_validate_static", rc == 0 and "static checks" in out.getvalue())
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                m.main(["validate", "--plan-dir", os.path.join(td, "plan"), "--trial", "--application-role", "arn:x"])
            check("cli_trial_requires_output_map", False)
        except SystemExit as e:
            check("cli_trial_requires_output_map", "output-prefix-map" in str(e))
        os.makedirs(os.path.join(td, "fleet"))
        for i, d in enumerate(datas):
            json.dump(d, open(os.path.join(td, "fleet", f"{i}.json"), "w"))
        with contextlib.redirect_stdout(io.StringIO()):
            rc = m.main(["fleet", "--cluster-dir", os.path.join(td, "fleet"), "--output", os.path.join(td, "f.md")])
        check("cli_fleet", rc == 0 and os.path.exists(os.path.join(td, "f.json")))

    print()
    if FAILURES:
        print(f"{len(FAILURES)} FAILURES: {FAILURES}")
        return 1
    print("All migration tests passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
