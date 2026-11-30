"""Summarize a day's raw meter files using PySpark."""

import argparse

from pyspark.sql import SparkSession, functions as F, types as T


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, help="Raw S3 or local path for one UTC date")
    parser.add_argument("--output", required=True, help="Destination for partitioned JSON summaries")
    args = parser.parse_args()

    reading = T.StructType([
        T.StructField("timestamp", T.StringType()),
        T.StructField("wh", T.LongType()),
    ])
    batch = T.StructType([
        T.StructField("building", T.StringType()),
        T.StructField("date", T.StringType()),
        T.StructField("readings", T.ArrayType(reading)),
    ])
    spark = SparkSession.builder.appName("campus-energy-daily").getOrCreate()
    try:
        intervals = (
            spark.read.schema(batch).json(args.input)
            .select("building", "date", F.explode("readings").alias("reading"))
            .select("building", "date", "reading.timestamp", "reading.wh")
        )
        # Replayed demo batches may overlap. Count each building interval once,
        # using the highest value as a deterministic policy for conflicting readings.
        distinct_intervals = intervals.groupBy("building", "date", "timestamp").agg(F.max("wh").alias("wh"))
        totals = distinct_intervals.groupBy("date", "building").agg(
            F.sum("wh").alias("total_wh"),
            F.max("wh").alias("peak_interval_wh"),
            F.count("*").alias("reading_count"),
        )
        totals.write.mode("overwrite").json(args.output)
    finally:
        spark.stop()


if __name__ == "__main__":
    main()
