# TPC-DS on Amazon EMR Serverless: DuckDB 2.0.1 (single node) vs Spark SQL

Companion code for the AWS Big Data Blog post *"Run DuckDB SQL on Apache Iceberg with Amazon EMR Serverless."*

This folder contains the scripts and the raw results behind a TPC-DS comparison of DuckDB and Spark SQL
on Amazon EMR Serverless, reading Apache Iceberg tables on Amazon S3.

NOTE: Our results derived from the TPC-DS dataset are not directly comparable to the official TPC-DS results due to setup differences.

This is sample code, for non-production usage. You should work with your security and legal teams to meet your organizational security, regulatory and compliance requirements before deployment.

## Before you start

- An AWS account in a Region that offers EMR Serverless (the results use us-east-1) and permission to create S3 buckets,
  IAM roles and EMR Serverless applications.
- Python 3 with `pip install duckdb==2.0.1 boto3==1.43.123` on your machine: `boto3` for
  `scripts/run-tpcds.py` (`duckdb` is only needed for the optional `scripts/make_queries.py`), which calls the EMR Serverless and S3 APIs with your AWS credentials (or `AWS_PROFILE`).
  Versions are pinned here and in `scripts/build_venv.sh`. DuckDB extensions are downloaded from the official DuckDB
  extension repository, and DuckDB refuses unsigned extensions by default.
- EMR Serverless vCPU quota. New accounts start at 16 concurrent vCPUs (see Service Quotas). The SF100 Iceberg conversion
  needs about 34 vCPU, so request an increase first. The account I tested in had a quota of 4000.
- A bucket, a job runtime role and an application. These commands create them
  (replace `amzn-s3-demo-bucket` with your bucket name):

```
export AWS_REGION=us-east-1
aws s3api create-bucket --bucket amzn-s3-demo-bucket --region $AWS_REGION

cat > trust.json <<'EOT'
{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"emr-serverless.amazonaws.com"},"Action":"sts:AssumeRole"}]}
EOT
cat > role-policy.json <<'EOT'
{"Version":"2012-10-17","Statement":[
 {"Effect":"Allow","Action":["s3:GetObject","s3:PutObject","s3:DeleteObject","s3:AbortMultipartUpload","s3:ListMultipartUploadParts"],"Resource":"arn:aws:s3:::amzn-s3-demo-bucket/*"},
 {"Effect":"Allow","Action":["s3:ListBucket","s3:GetBucketLocation","s3:ListBucketMultipartUploads"],"Resource":"arn:aws:s3:::amzn-s3-demo-bucket"},
 {"Effect":"Allow","Action":["glue:GetCatalog","glue:GetDatabase","glue:GetDatabases","glue:CreateDatabase","glue:GetTable","glue:GetTables","glue:CreateTable","glue:UpdateTable","glue:DeleteTable"],"Resource":"*"}]}
EOT
aws iam create-role --role-name tpcds-job-runtime-role --assume-role-policy-document file://trust.json
aws iam put-role-policy --role-name tpcds-job-runtime-role --policy-name bucket-access --policy-document file://role-policy.json
aws emr-serverless create-application --name tpcds --type SPARK --release-label emr-spark-8.2.0 --architecture X86_64
```

The last command prints the application id. The role ARN is `arn:aws:iam::<your-account-id>:role/tpcds-job-runtime-role`.
Wait a few seconds before using a new role: IAM needs a moment to propagate it.

## Quick start

A first run at SF100 (about 100 GB) on 8 vCPU for both engines. In the published runs the DuckDB job took 13.5 minutes
and the Spark SQL job 33.9 minutes.

```
export EMR_APP_ID=<application-id>            # EMR Serverless application: Spark, emr-spark-8.2.0, x86_64
export EXEC_ROLE_ARN=<job-runtime-role-arn>   # read/write on the bucket, write on logs/
export S3_BUCKET=s3://<your-bucket>
export OUTDIR=../my-results                   # relative to scripts/; keeps the published results/ untouched

# 1. In AWS CloudShell (Amazon Linux 2023): build and upload the DuckDB 2.0.1 and tpcds extension archives.
#    Get the script into CloudShell first, for example: upload it with
#    aws s3 cp scripts/build_venv.sh $S3_BUCKET/tools/build_venv.sh, then in CloudShell (with S3_BUCKET exported):
#    aws s3 cp $S3_BUCKET/tools/build_venv.sh .
bash build_venv.sh

# 2. Upload the published query files (queries/) and the scripts
python3 scripts/run-tpcds.py upload-queries
aws s3 cp scripts/ $S3_BUCKET/scripts/ --recursive --exclude "*" --include "tpcds_*.py"

# 3. Create the SF100 data and the Apache Iceberg tables
python3 scripts/run-tpcds.py gen-sf100
python3 scripts/run-tpcds.py iceberg-sf100

# 4. Run both engines at 8 vCPU
REPEAT=1 python3 scripts/run-tpcds.py duckdb-sf100-d8 spark-sf100-8
```

Per-query times (`best`, `all`) and billed resources land in `my-results/duckdb-sf100-d8.json` and `my-results/spark-sf100-8.json`;
compare them with the same files in `results/`.
Set `spark.emr-serverless.driver.disk` generously for DuckDB: it spills to local disk (see "Job configuration").
`run-tpcds.py` already sets 100 GB (8 and 16 vCPU) or 200 GB (32 vCPU). If you submit the jobs another way and keep the
default driver disk, DuckDB can run out of temporary space and queries can fail. With these settings, DuckDB 2.0.1
completed all 99 queries at every size (see "Query completion").
`scripts/analyze_results.py` needs the full set of runs, so use it on the provided `results/` folder.

What you should see at the end: both jobs finish with all 99 queries completed and the same row counts. In the
published runs the 99 queries added up to 533.4 s for DuckDB 2.0.1 and 2,002.9 s for Spark SQL, with DuckDB faster on
98 of the 99. The runs were not isolated (see "Notes and limits"), so expect your times to differ somewhat from the
ones in `results/`.

## What was measured

- All 99 TPC-DS queries at scale factors (SF) 100 and 1000, roughly 100 GB and 1 TB of raw data.
- Engine A: DuckDB 2.0.1, a patch release of the DuckDB 2.0 long-term support (LTS) line, on one EMR Serverless
  driver of 8, 16 or 32 vCPU, no executors. Official signed extensions: httpfs f71cfdb4bf, aws 9ba41b09a0,
  avro 4176191c96, iceberg f979b5b28a (engine source_id 8d78114e90).
- Engine B: Spark SQL on Apache Spark 4.1.3 on the same application, with the same total vCPUs as 4-vCPU executors.
- Same Apache Iceberg tables for both engines (Parquet with zstd, unpartitioned), registered in the AWS Glue Data
  Catalog, one Glue database per scale factor (`tpcds_sf100`, `tpcds_sf1000`).
- Catalog: both engines look up each table by name in the AWS Glue Data Catalog. Spark SQL uses the Iceberg
  `GlueCatalog`; DuckDB attaches the catalog with `ATTACH '<account id>' AS glue_catalog (TYPE iceberg, ENDPOINT_TYPE 'glue')`
  and reads `glue_catalog.<database>.<table>`, as the blog post shows. The catalog only affects how an engine looks up
  a table's metadata, not how it scans the data.
- EMR Serverless release emr-spark-8.2.0 (Apache Spark 4.1.3), x86_64, Python 3.11, us-east-1. All 8 benchmark jobs
  ran in one run on 6 December 2026 on one application with the same tables.
- Both engines with default settings. DuckDB attaches the Glue Data Catalog and reads the tables through views on `glue_catalog`.
- Query results: each query's complete result is fetched to the driver (`fetchall()` in DuckDB, `collect()` in Spark SQL)
  and only the row count is kept. The scripts do not write query results to Amazon S3 or to an Iceberg table, so the
  timings cover query execution and result retrieval.
- Scope: DuckDB compared with Spark SQL on Amazon EMR Serverless only. This is not a comparison with Amazon Athena,
  Amazon Redshift or other engines, and the results should not be read as one.

## Layout

```
scripts/
  run-tpcds.py              submits jobs to EMR Serverless, waits, and saves per-query results to results/
  build_venv.sh             builds the DuckDB venv archive and the tpcds extension archive and uploads them to S3
  make_queries.py           optional: writes queries-duckdb.json and queries-spark.json from the DuckDB tpcds extension
  tpcds_gen.py              DuckDB dsdgen -> Parquet on S3 (SF100)
  tpcds_to_iceberg.py       Spark: Parquet -> Iceberg tables
  tpcds_text_to_iceberg.py  Spark: pipe-delimited text (AWS public dataset, SF1000) -> Iceberg tables
  tpcds_duckdb.py           DuckDB runner, default settings
  tpcds_spark.py            Spark SQL runner
  analyze_results.py        recomputes the table in "Results" from results/
  tpcds-schema.json         table schemas used for the text-to-Iceberg conversion
queries/                    the 99 query texts used for the published results (queries-duckdb.json, queries-spark.json)
results/                    per-query timings and billed resources for every job (see "Results files")
```

## Configure

Set these before running `run-tpcds.py`:

| Variable | Meaning |
|---|---|
| `EMR_APP_ID` | EMR Serverless application (Spark, emr-spark-8.2.0, x86_64) |
| `EXEC_ROLE_ARN` | job runtime role: read/write on the bucket, write on `logs/` |
| `S3_BUCKET` | `s3://<your-bucket>` that holds `envs/`, `scripts/`, `tpcds/` and `logs/` |
| `AWS_REGION` | default `us-east-1` |
| `AWS_PROFILE` | optional; use a profile whose credentials refresh themselves for long runs. If credentials expire, the runner stops polling and prints the job run id; run `label@jobRunId` to attach again |
| `REPEAT`, `TIMEOUT`, `ONLY`, `OUTDIR` | runs per query (default 2), per-query timeout in seconds (default 900), a list such as `19,64`, output folder (relative to `scripts/`; use `../my-results`) |

## Reproduce

1. Build the archives in AWS CloudShell (Amazon Linux 2023, x86_64): `S3_BUCKET=s3://<your-bucket> bash scripts/build_venv.sh`.
   This creates `envs/duckdb201_env.tar.gz` (DuckDB 2.0.1 with the httpfs, aws, avro and iceberg extensions)
   and `envs/tpcds_ext.tar.gz` (the tpcds extension, only needed to generate data). The archive script is adapted
   from the steps used for the original runs and was run end to end in CloudShell for this example.
2. Upload the published query files (`queries/`, the ones the results were produced with) and the scripts:
   ```
   python3 scripts/run-tpcds.py upload-queries
   aws s3 cp scripts/tpcds-schema.json   $S3_BUCKET/tpcds/tpcds-schema.json
   aws s3 cp scripts/ $S3_BUCKET/scripts/ --recursive --exclude "*" --include "tpcds_*.py"
   ```
   `upload-queries` copies `queries/queries-duckdb.json` and `queries/queries-spark.json` to `$S3_BUCKET/tpcds/`. These
   files came from the DuckDB 1.4.4 `tpcds` extension. `scripts/make_queries.py` is optional: it writes the same files
   (0 differences) only in an environment with `duckdb==1.4.4`. Run with DuckDB 2.0.1, it writes different text for
   20 of the 99 queries (8 differ in substance, for example Q18, Q41 and Q99).
3. Create the data and the Iceberg tables (labels run in parallel when given on one command line):
   ```
   python3 scripts/run-tpcds.py gen-sf100
   python3 scripts/run-tpcds.py iceberg-sf100
   ```
   SF1000 uses the AWS public TPC-DS dataset (about 360 GB of gzip-compressed pipe-delimited text, dsdgen 2.13).
   Copy it in the same Region with
   `aws s3 sync s3://redshift-downloads/TPC-DS/2.13/1TB/ $S3_BUCKET/tpcds/text/sf1000/ --region us-east-1 --copy-props none`
   (`--copy-props none` is required: the public bucket denies reading object tags). Then run
   `python3 scripts/run-tpcds.py txticeberg-sf1000` (about 14 minutes with 128 vCPU of executors).
   Tables are registered in the Glue database `tpcds_sf<N>`, and their files end up under
   `$S3_BUCKET/tpcds/warehouse_sf<N>/`.
4. Run the benchmark (set `OUTDIR=../my-results` so your runs land in `my-results/` and do not overwrite the published `results/`). The label is `<engine>-sf<scale>-<size>`:
   ```
   REPEAT=1 python3 scripts/run-tpcds.py duckdb-sf100-d8 duckdb-sf100-d16 duckdb-sf100-d32 spark-sf100-8 spark-sf100-16 spark-sf100-32
   REPEAT=1 TIMEOUT=1800 python3 scripts/run-tpcds.py duckdb-sf1000-d32 spark-sf1000-32
   ```
5. `python3 scripts/analyze_results.py results` prints the summary below.

## Job configuration

| Engine | Setting |
|---|---|
| DuckDB, 8 vCPU | `spark.driver.cores=8`, `spark.driver.memory=30g`, `spark.emr-serverless.driver.disk=100g` |
| DuckDB, 16 vCPU | `spark.driver.cores=16`, `spark.driver.memory=60g`, `spark.emr-serverless.driver.disk=100g` |
| DuckDB, 32 vCPU | `spark.driver.cores=32`, `spark.driver.memory=109g`, `spark.emr-serverless.driver.disk=200g` |
| Spark SQL | 2, 4 or 8 executors of 4 vCPU and 14 GB for the 8, 16 and 32 vCPU budgets, dynamic allocation off, 2 vCPU / 8 GB driver (not counted in the budget); `spark.emr-serverless.executor.disk=100g` at SF100, `=200g` at SF1000 |

The Spark executor disk is an infrastructure setting, not an engine setting. With the 20 GB default, an executor ran
out of disk on Q40 at SF100 with 8 vCPU, so `run-tpcds.py` gives each executor 100 GB at SF100 and 200 GB (the
standard-disk maximum) at SF1000. EMR Serverless bills disk above 20 GB per worker: in the published runs that is 2.3% to
2.7% of each SF100 Spark SQL job's cost and 5.9% at SF1000.

DuckDB spills to the driver's local disk, and its temporary-directory limit follows the disk size (by default 90% of
the available disk space). This is why the disk setting matters: with too little disk, queries that spill a lot can
fail with an out-of-temporary-space error.

## Results

Totals are sums of the median per-query times over the queries completed on both engines: all 99 in every configuration.
SF100 and SF1000 have one run per query. Query time is the sum of the 99 query medians (Spark SQL divided by DuckDB gives
the speed multiple). Job time is the whole job from start to finish, and it is the basis of the billed usage and cost.
The cost column divides the cost of the Spark SQL job by that of the DuckDB job (list rates, see "How the cost is
computed" below).

```
scale   vCPU  DuckDB s   Spark s  ratio   n   cost
SF100      8     533.4    2002.9   3.76  99   3.06
SF100     16     359.2    1276.2   3.55  99   2.25
SF100     32     256.6     846.9   3.30  99   1.80
SF1000    32    1851.7    6397.8   3.46  99   3.35
```

DuckDB was 3.3 to 3.8 times faster in query time, and the Spark SQL job cost 1.80 to 3.35 times as much as the DuckDB job.
"n" is the number of queries compared. DuckDB was faster on at least 98 of the 99 queries in every configuration: on 99 at
SF100 on 32 vCPU, on 98 at SF100 on 8 vCPU, on 98 at SF100 on 16 vCPU and on 99 at SF1000. The only query where Spark
SQL was as fast or faster is Q9 at SF100, on 8 and 16 vCPU (by 2.4 and 0.3 s).

How the cost is computed. Each job's billed usage (vCPU-hours, memory GB-hours and storage GB-hours, from `billed` in the
results files) is multiplied by the EMR Serverless rate for that resource and added up, using the on-demand list rates in us-east-1 at the time of the run (6 December 2026) on the Amazon EMR pricing page (https://aws.amazon.com/emr/pricing/): $0.052624 per vCPU-hour, $0.0057785 per memory GB-hour, and $0.000111 per storage GB-hour. All USD prices in this post are for US East (N. Virginia) (us-east-1); prices vary by Region and change over time. Total cost (USD) is the cost of each job. Rel. cost divides the Spark SQL job cost by the DuckDB job cost for the same configuration (DuckDB = 1.00). Total cost (relative) divides the total cost of each job by the lowest total cost in the table, which is DuckDB at SF100 with 8 vCPU (= 1.00).

| Config | Engine | Query time (s) | Job time (min) | vCPU-h | Mem GB-h | Storage GB-h | Rel. cost | Total cost (USD, us-east-1) | Total cost (relative) |
|---|---|---|---|---|---|---|---|---|---|
| SF100 8 vCPU | DuckDB | 533.4 | 13.5 | 1.80 | 8.11 | 18.0 | 1.00 | 0.144 | 1.00 |
| SF100 8 vCPU | Spark SQL | 2,002.9 | 33.9 | 5.63 | 23.07 | 89.9 | 3.06 | 0.439 | 3.06 |
| SF100 16 vCPU | DuckDB | 359.2 | 10.6 | 2.84 | 12.78 | 14.2 | 1.00 | 0.225 | 1.56 |
| SF100 16 vCPU | Spark SQL | 1,276.2 | 21.9 | 6.50 | 26.35 | 115.3 | 2.25 | 0.507 | 3.53 |
| SF100 32 vCPU | DuckDB | 256.6 | 8.9 | 4.74 | 17.77 | 26.7 | 1.00 | 0.355 | 2.47 |
| SF100 32 vCPU | Spark SQL | 846.9 | 14.7 | 8.20 | 33.03 | 154.1 | 1.80 | 0.639 | 4.45 |
| SF1000 32 vCPU | DuckDB | 1,851.7 | 36.5 | 19.48 | 73.03 | 109.6 | 1.00 | 1.46 | 10.15 |
| SF1000 32 vCPU | Spark SQL | 6,397.8 | 107.2 | 60.62 | 244.27 | 2,567.2 | 3.35 | 4.89 | 34.01 |

The cost ratio is lower than the speed ratio because of time that is billed but not timed. `tpcds_duckdb.py` opens a
fresh connection for every run, and loading the extensions and creating the 24 table views happens before the timer
starts. Together with worker start-up, about 275 to 280 s per DuckDB job at SF100 and 340 s at SF1000 was billed but not
timed. A normal job does the setup once, so this overhead comes from the benchmark method rather than from running
DuckDB on EMR Serverless. The extra disk DuckDB used is under 1.5% of its job cost. Reusing one connection would cut
this overhead, so the cost ratios are conservative for DuckDB.

These results fit DuckDB's sweet spot: analytical queries on data that fits on one node, up to about 1 TB here.
For larger data, many concurrent users or long-running pipelines, Spark on Amazon EMR remains the better choice.
The two are complementary: pick the engine per workload.

### Query completion

DuckDB 2.0.1 and Spark SQL completed all 99 queries in all four configurations, and their row counts match for every
query. Each of the 8 jobs ran once and finished all 99 queries in that run, with no errors, timeouts or reruns.
If a job ends early (for example a driver killed for exceeding memory, exit code 137), set `ONLY` to the query numbers
that are missing and retry. Set `OUTDIR` explicitly for retries so they do not overwrite earlier results.

## Results files

Each file in `results/` is one job: `label`, `state`, `duration_s`, `billed` (vCPU-hours, memory GB-hours, storage
GB-hours), `misc` (engine version and settings echoed by the job) and `queries` (one record per query:
`q`, `best`, `all` timed runs in seconds, `rows`, `error`). Job run ids and account details were removed, and the
bucket name is replaced by `amzn-s3-demo-bucket`, in every results file.

| Folder | Content |
|---|---|
| `results/*.json` | DuckDB 2.0.1 and Spark SQL runs for SF100 on emr-spark-8.2.0 |
| `results/sf1000/` | DuckDB 2.0.1 and Spark SQL runs for SF1000 on emr-spark-8.2.0 |

The analysis covers the 8 benchmark jobs at SF100 and SF1000; other files in `results/` are not used. The data-generation and Iceberg-conversion jobs (`gen-sf<N>`,
`iceberg-sf<N>`, `txticeberg-sf1000`) were not part of the published run: the benchmark jobs read Iceberg tables
created beforehand with these scripts.

## Notes and limits

- The runs were not isolated: all 8 jobs were submitted at once and ran at the same time on separate workers
  reading the same bucket.
- Time covers query execution plus fetching the results. Job submission and worker start-up are not included, and
  neither is opening the fresh DuckDB connection for each run (see Results).
- Each engine and configuration was run once; DuckDB 2.0.1 and Spark SQL ran in the same run, on the same
  application and tables.
- SF100 data comes from DuckDB's dsdgen. SF1000 comes from the AWS public dataset, so row counts match the
  TPC-DS specification for the eight largest tables but the files were not produced by the same generator.
- Governance: the job runtime role needs Glue permissions on the catalog and S3 permissions on the table files, and
  this example does not use AWS Lake Formation. Catalog-level controls such as Lake Formation row, column or cell
  permissions are therefore not enforced. If you adapt this to a governed data lake, enforce access with your own
  controls, such as S3 and IAM permissions limited to the data the job may read.

## Clean up

The jobs, the application and the data cost money while they exist. When you are done, delete them
(use the same names as in "Before you start"):

```
aws emr-serverless stop-application --application-id $EMR_APP_ID
aws emr-serverless delete-application --application-id $EMR_APP_ID     # wait until the application is STOPPED
aws glue delete-database --name tpcds_sf100       # also tpcds_sf1000 if you created it; deletes the table entries
aws s3 rb s3://amzn-s3-demo-bucket --force                              # deletes ALL objects in the bucket
aws iam delete-role-policy --role-name tpcds-job-runtime-role --policy-name bucket-access
aws iam delete-role --role-name tpcds-job-runtime-role
```

Check that nothing is left with `aws emr-serverless list-applications` and `aws s3 ls`. S3 storage for the SF1000 data
is a few hundred GiB, so remove it promptly.
