"""NAI v9: 毎朝のお知らせを送る Lambda

EventBridge Scheduler から15分ごとに起動される。
バトラー設定の「お知らせの時刻」を過ぎていて、今日まだ送っていなければ、お知らせを作って送る。
（時刻を画面から変えられるように、決まった時刻ではなく15分ごとに確かめる方式にしている）
"""
from datetime import datetime, timedelta, timezone

import boto3

import butler
import config
import store

JST = timezone(timedelta(hours=9))
LATE_LIMIT = timedelta(hours=2)  # 予定の時刻から2時間以上たっていたら、その日は送らない（夜中に届かないように）


def lambda_handler(event, context):
    settings = butler.get_settings()
    now = datetime.now(JST)
    today = now.strftime("%Y-%m-%d")
    if not settings["notify_enabled"]:
        return {"sent": False, "reason": "お知らせはオフ"}
    if settings.get("last_sent_date") == today:
        return {"sent": False, "reason": "今日はもう送った"}
    hour, minute = (int(x) for x in settings["notify_time"].split(":"))
    scheduled = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if not (scheduled <= now < scheduled + LATE_LIMIT):
        return {"sent": False, "reason": "時刻ではない"}

    bedrock = boto3.client("bedrock-runtime", region_name=config.REGION)
    text, cost = butler.compose_briefing(bedrock)
    butler.save_briefing(text, sent_date=today)
    store.add_monthly_usage(cost)
    butler.send_email(text)
    print(f"お知らせを送りました（{len(text)} 文字）")
    return {"sent": True}
