# Query files used for the published results

`queries-duckdb.json` and `queries-spark.json` hold the 99 TPC-DS query texts (keys "1" to "99") that the
published runs in `results/` executed. They are the same bytes as `s3://<bucket>/tpcds/queries-duckdb.json` and
`queries-spark.json` that the benchmark jobs read. The Spark file differs from the DuckDB file only in
double-quoted column aliases, which are backticks for Spark SQL (queries 16, 32, 50, 62, 92, 94, 95 and 99).

Upload them as the reproduction step, so you run exactly the queries behind the published numbers:

```
python3 scripts/run-tpcds.py upload-queries
```

or with the AWS CLI: `aws s3 cp queries/ $S3_BUCKET/tpcds/ --recursive --exclude "*" --include "queries-*.json"`.

`scripts/make_queries.py` is optional. It writes the same files from the queries shipped with the DuckDB `tpcds`
extension, and it reproduces these files byte for byte (0 differences) only with `duckdb==1.4.4`. With DuckDB 2.0.x
it writes different text for 20 of the 99 queries (8 differ in substance, for example Q18, Q41 and Q99).

The queries come from the TPC-DS benchmark via the DuckDB `tpcds` extension; see `THIRD-PARTY-LICENSES`.
