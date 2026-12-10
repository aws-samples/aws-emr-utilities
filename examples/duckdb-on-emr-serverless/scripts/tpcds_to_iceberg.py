# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Convert the generated TPC-DS Parquet files to Apache Iceberg tables (AWS Glue Data Catalog).

Runs as a Spark job. Each table is registered in the Glue database <database> (created if missing) and its
files land under <warehouse>. Spark reads it as demo.<database>.<table>, DuckDB as glue_catalog.<database>.<table>.

Args: <s3_parquet_prefix> <s3_warehouse> <glue_database>
"""
import json
import sys
import time

from pyspark.sql import SparkSession

SRC = sys.argv[1].rstrip("/")
WAREHOUSE = sys.argv[2].rstrip("/")
DB = sys.argv[3]

spark = (
    SparkSession.builder.appName("tpcds-to-iceberg")
    .config("spark.sql.extensions", "org.apache.iceberg.spark.extensions.IcebergSparkSessionExtensions")
    .config("spark.sql.catalog.demo", "org.apache.iceberg.spark.SparkCatalog")
    .config("spark.sql.catalog.demo.catalog-impl", "org.apache.iceberg.aws.glue.GlueCatalog")
    .config("spark.sql.catalog.demo.io-impl", "org.apache.iceberg.aws.s3.S3FileIO")
    .config("spark.sql.catalog.demo.warehouse", WAREHOUSE)
    .getOrCreate()
)

TABLES = ["call_center", "catalog_page", "catalog_returns", "catalog_sales", "customer",
          "customer_address", "customer_demographics", "date_dim", "household_demographics",
          "income_band", "inventory", "item", "promotion", "reason", "ship_mode", "store",
          "store_returns", "store_sales", "time_dim", "warehouse", "web_page", "web_returns",
          "web_sales", "web_site"]

spark.sql(f"CREATE NAMESPACE IF NOT EXISTS demo.{DB}")
report = {}
for t in TABLES:
    t0 = time.perf_counter()
    df = spark.read.parquet(f"{SRC}/{t}")
    (df.writeTo(f"demo.{DB}.{t}").using("iceberg")
       .tableProperty("write.parquet.compression-codec", "zstd")
       .createOrReplace())
    rows = spark.table(f"demo.{DB}.{t}").count()
    report[t] = {"rows": rows, "s": round(time.perf_counter() - t0, 1)}
    print(f"ICEBERG {t}: rows={rows} {report[t]['s']}s", flush=True)
print("TPCDS_ICEBERG_JSON=" + json.dumps(report), flush=True)
spark.stop()
