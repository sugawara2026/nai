"""NAI v3: 会話の保存（DynamoDB）

テーブル:
  nai-conversations : 会話1つにつき1行（タイトル、モデル、作成・更新日時）
  nai-messages      : 発言1つにつき1行（会話ID＋番号で並ぶ）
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

_db = None


def _tables():
    global _db
    if _db is None:
        _db = boto3.resource("dynamodb", region_name=config.REGION)
    return _db.Table(CONVERSATIONS_TABLE), _db.Table(MESSAGES_TABLE)


def _now():
    return datetime.now(JST).isoformat(timespec="seconds")


def make_title(text):
    """最初の質問から会話のタイトルを作る（1行目の先頭30文字）"""
    first_line = text.strip().splitlines()[0] if text.strip() else "新しい会話"
    return first_line[:30] + ("…" if len(first_line) > 30 else "")


def create_conversation(first_text, model_id):
    conversations, _ = _tables()
    now = _now()
    item = {
        "conversation_id": uuid.uuid4().hex,
        "title": make_title(first_text),
        "model_id": model_id,
        "created_at": now,
        "updated_at": now,
    }
    conversations.put_item(Item=item)
    return item


def get_conversation(conversation_id):
    conversations, _ = _tables()
    return conversations.get_item(Key={"conversation_id": conversation_id}).get("Item")


def list_conversations():
    """会話の一覧（更新が新しい順）"""
    conversations, _ = _tables()
    items, kwargs = [], {}
    while True:
        res = conversations.scan(**kwargs)
        items.extend(res.get("Items", []))
        if "LastEvaluatedKey" not in res:
            break
        kwargs["ExclusiveStartKey"] = res["LastEvaluatedKey"]
    items.sort(key=lambda x: x.get("updated_at", ""), reverse=True)
    return [
        {"id": i["conversation_id"], "title": i.get("title", ""), "updated_at": i.get("updated_at", "")}
        for i in items
    ]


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


def add_exchange(conversation_id, user_text, reply, model_id, input_tokens=0, output_tokens=0):
    """あなたの発言と AI の回答を、続けて2行保存する"""
    _, messages = _tables()
    now = _now()
    # 発言の順番。ミリ秒の時刻×10 にして、同じ瞬間でも「発言→回答」の順で重ならないようにする
    base = (time.time_ns() // 1_000_000) * 10
    with messages.batch_writer() as batch:
        batch.put_item(Item={
            "conversation_id": conversation_id, "seq": base, "role": "user",
            "text": user_text, "created_at": now,
        })
        batch.put_item(Item={
            "conversation_id": conversation_id, "seq": base + 1, "role": "assistant",
            "text": reply, "model_id": model_id,
            "input_tokens": int(input_tokens), "output_tokens": int(output_tokens),
            "created_at": now,
        })


def touch_conversation(conversation_id, model_id):
    """会話の更新日時と、最後に使ったモデルを記録する"""
    conversations, _ = _tables()
    conversations.update_item(
        Key={"conversation_id": conversation_id},
        UpdateExpression="SET updated_at = :u, model_id = :m",
        ExpressionAttributeValues={":u": _now(), ":m": model_id},
    )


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
