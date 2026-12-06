"""NAI v4: 今月の AWS の請求額を、1日1回 Cost Explorer から取ってきて保存する

EventBridge Scheduler から毎朝起動される。
Cost Explorer の API は1回ごとに少額（0.01ドル）かかるため、1日1回だけ呼ぶ。
"""
import os
from datetime import datetime, timedelta, timezone

import boto3

JST = timezone(timedelta(hours=9))
USAGE_TABLE = os.environ.get("NAI_USAGE_TABLE", "nai-usage")


def lambda_handler(event, context):
    today = datetime.now(JST).date()
    start = today.replace(day=1)
    end = today + timedelta(days=1)  # Cost Explorer の終わりの日は「その日を含まない」

    # Cost Explorer はバージニア北部（us-east-1）にしかない
    ce = boto3.client("ce", region_name="us-east-1")
    res = ce.get_cost_and_usage(
        TimePeriod={"Start": start.isoformat(), "End": end.isoformat()},
        Granularity="MONTHLY",
        Metrics=["UnblendedCost"],
    )
    total = sum(float(r["Total"]["UnblendedCost"]["Amount"]) for r in res["ResultsByTime"])

    table = boto3.resource("dynamodb").Table(USAGE_TABLE)
    table.update_item(
        Key={"month": start.strftime("%Y-%m")},
        UpdateExpression="SET aws_bill_usd = :b, aws_bill_updated_at = :t",
        ExpressionAttributeValues={
            ":b": f"{total:.4f}",
            ":t": datetime.now(JST).isoformat(timespec="minutes"),
        },
    )
    print(f"{start:%Y-%m} の AWS 請求額: {total:.4f} USD")
    return {"month": start.strftime("%Y-%m"), "aws_bill_usd": round(total, 4)}
