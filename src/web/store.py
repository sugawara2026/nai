"""NAI v3: 会話の保存（DynamoDB）

テーブル:
  nai-conversations : 会話1つにつき1行（タイトル、モデル、作成・更新日時、会話の使用料）
  nai-messages      : 発言1つにつき1行（会話ID＋番号で並ぶ）
  nai-usage         : 月ごとに1行（その月の Bedrock の使用料、AWS の請求額）

使用料は「100万分の1ドル」単位の整数（micro USD）で保存する。
"""
import os
import time
import uuid
from datetime import datetime, timedelta, timezone

import boto3
from boto3.dynamodb.conditions import Key

import config

JST = timezone(timedelta(hours=9))

CONVERSATIONS_TABLE = os.environ.get("NAI_CONVERSATIONS_TABLE", "nai-conversations")
MESSAGES_TABLE = os.environ.get("NAI_MESSAGES_TABLE", "nai-messages")
USAGE_TABLE = os.environ.get("NAI_USAGE_TABLE", "nai-usage")

_db = None


def _resource():
    global _db
    if _db is None:
        _db = boto3.resource("dynamodb", region_name=config.REGION)
    return _db


def _tables():
    db = _resource()
    return db.Table(CONVERSATIONS_TABLE), db.Table(MESSAGES_TABLE)


def this_month():
    return datetime.now(JST).strftime("%Y-%m")


def _now():
    return datetime.now(JST).isoformat(timespec="seconds")


def make_title(text):
    """最初の質問から会話のタイトルを作る（1行目の先頭30文字）"""
    first_line = text.strip().splitlines()[0] if text.strip() else "新しい会話"
    return first_line[:30] + ("…" if len(first_line) > 30 else "")


def create_conversation(first_text, model_id, project_id=None, agent_id=None, auto_route=False):
    conversations, _ = _tables()
    now = _now()
    item = {
        "conversation_id": uuid.uuid4().hex,
        "title": make_title(first_text),
        "model_id": model_id,
        "created_at": now,
        "updated_at": now,
    }
    if project_id:
        item["project_id"] = project_id
    if agent_id:
        item["agent_id"] = agent_id
    if auto_route:
        item["auto_route"] = True
    conversations.put_item(Item=item)
    return item


def get_conversation(conversation_id):
    conversations, _ = _tables()
    return conversations.get_item(Key={"conversation_id": conversation_id}).get("Item")


def list_conversations(project_id=None):
    """会話の一覧（更新が新しい順）。project_id を指定すると、そのプロジェクトの会話だけ"""
    conversations, _ = _tables()
    items, kwargs = [], {}
    while True:
        res = conversations.scan(**kwargs)
        items.extend(res.get("Items", []))
        if "LastEvaluatedKey" not in res:
            break
        kwargs["ExclusiveStartKey"] = res["LastEvaluatedKey"]
    if project_id:
        items = [i for i in items if i.get("project_id") == project_id]
    items.sort(key=lambda x: x.get("updated_at", ""), reverse=True)
    return [
        {
            "id": i["conversation_id"], "title": i.get("title", ""),
            "updated_at": i.get("updated_at", ""), "project_id": i.get("project_id"),
        }
        for i in items
    ]


def clear_project(project_id):
    """プロジェクトを削除したとき、その中の会話を「プロジェクトなし」に戻す"""
    conversations, _ = _tables()
    for c in list_conversations(project_id):
        conversations.update_item(
            Key={"conversation_id": c["id"]},
            UpdateExpression="REMOVE project_id",
        )


def get_messages(conversation_id):
    """会話の発言を、古い順に全部取り出す"""
    _, messages = _tables()
    items, kwargs = [], {"KeyConditionExpression": Key("conversation_id").eq(conversation_id)}
    while True:
        res = messages.query(**kwargs)
        items.extend(res.get("Items", []))
        if "LastEvaluatedKey" not in res:
            break
        kwargs["ExclusiveStartKey"] = res["LastEvaluatedKey"]
    return items


def add_exchange(conversation_id, user_text, reply, model_id, input_tokens=0, output_tokens=0, cost_micro=0,
                 file_ids=None, agent_id="", tools_used=None):
    """あなたの発言（添付ファイルの ID も）と AI の回答を、続けて2行保存する"""
    _, messages = _tables()
    now = _now()
    # 発言の順番。ミリ秒の時刻×10 にして、同じ瞬間でも「発言→回答」の順で重ならないようにする
    base = (time.time_ns() // 1_000_000) * 10
    with messages.batch_writer() as batch:
        user_item = {
            "conversation_id": conversation_id, "seq": base, "role": "user",
            "text": user_text, "created_at": now,
        }
        if file_ids:
            user_item["file_ids"] = list(file_ids)
        batch.put_item(Item=user_item)
        batch.put_item(Item={
            "conversation_id": conversation_id, "seq": base + 1, "role": "assistant",
            "text": reply, "model_id": model_id,
            "input_tokens": int(input_tokens), "output_tokens": int(output_tokens),
            "cost_micro_usd": int(cost_micro),
            "agent_id": agent_id or "",
            "tools_used": list(tools_used or []),
            "created_at": now,
        })


def touch_conversation(conversation_id, model_id, cost_micro=0, agent_id="", auto_route=False):
    """会話の更新日時・最後に使ったモデルとエージェントを記録し、会話の使用料に足す。足したあとの合計を返す"""
    conversations, _ = _tables()
    res = conversations.update_item(
        Key={"conversation_id": conversation_id},
        UpdateExpression="SET updated_at = :u, model_id = :m, agent_id = :a, auto_route = :r ADD cost_micro_usd :c",
        ExpressionAttributeValues={
            ":u": _now(), ":m": model_id, ":a": agent_id or "", ":r": bool(auto_route), ":c": int(cost_micro),
        },
        ReturnValues="UPDATED_NEW",
    )
    return int(res.get("Attributes", {}).get("cost_micro_usd", 0))


def add_monthly_usage(cost_micro):
    """今月の Bedrock の使用料に足す。足したあとの合計を返す"""
    usage = _resource().Table(USAGE_TABLE)
    res = usage.update_item(
        Key={"month": this_month()},
        UpdateExpression="ADD bedrock_micro_usd :c",
        ExpressionAttributeValues={":c": int(cost_micro)},
        ReturnValues="UPDATED_NEW",
    )
    return int(res.get("Attributes", {}).get("bedrock_micro_usd", 0))


def get_monthly_usage():
    """今月の使用料と、AWS の請求額（1日1回取得したもの）"""
    usage = _resource().Table(USAGE_TABLE)
    item = usage.get_item(Key={"month": this_month()}).get("Item", {})
    return {
        "bedrock_micro_usd": int(item.get("bedrock_micro_usd", 0)),
        "aws_bill_usd": item.get("aws_bill_usd"),
        "aws_bill_updated_at": item.get("aws_bill_updated_at"),
    }


def rename_conversation(conversation_id, title):
    conversations, _ = _tables()
    conversations.update_item(
        Key={"conversation_id": conversation_id},
        UpdateExpression="SET title = :t",
        ExpressionAttributeValues={":t": title},
        ConditionExpression="attribute_exists(conversation_id)",
    )


def delete_conversation(conversation_id):
    """会話と、その中の発言をすべて削除する"""
    conversations, messages = _tables()
    with messages.batch_writer() as batch:
        for m in get_messages(conversation_id):
            batch.delete_item(Key={"conversation_id": conversation_id, "seq": m["seq"]})
    conversations.delete_item(Key={"conversation_id": conversation_id})
