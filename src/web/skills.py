"""NAI v7.1: スキル（DynamoDB: nai-skills）

スキルは「名前」「説明」「本文（Markdown の手順やひな形）」を持つ。
AI には名前と説明だけを見せ、必要なときに load_skill の道具で本文を読ませる。
"""
import os
import uuid
from datetime import datetime, timedelta, timezone

import boto3

import config

JST = timezone(timedelta(hours=9))
SKILLS_TABLE = os.environ.get("NAI_SKILLS_TABLE", "nai-skills")

MAX_NAME = 40
MAX_DESCRIPTION = 200
MAX_BODY = 20000

_db = None


def table():
    global _db
    if _db is None:
        _db = boto3.resource("dynamodb", region_name=config.REGION)
    return _db.Table(SKILLS_TABLE)


def _now():
    return datetime.now(JST).isoformat(timespec="seconds")


def public(item):
    return {
        "id": item["skill_id"],
        "name": item.get("name", ""),
        "description": item.get("description", ""),
        "body": item.get("body", ""),
        "updated_at": item.get("updated_at", ""),
    }


def get(skill_id):
    return table().get_item(Key={"skill_id": skill_id}).get("Item")


def list_all():
    items, kwargs = [], {}
    while True:
        res = table().scan(**kwargs)
        items.extend(res.get("Items", []))
        if "LastEvaluatedKey" not in res:
            break
        kwargs["ExclusiveStartKey"] = res["LastEvaluatedKey"]
    items.sort(key=lambda x: x.get("name", ""))
    return [public(i) for i in items]


def create(name, description, body):
    now = _now()
    item = {
        "skill_id": uuid.uuid4().hex, "name": name, "description": description, "body": body,
        "created_at": now, "updated_at": now,
    }
    table().put_item(Item=item)
    return public(item)


def update(skill_id, name, description, body):
    table().update_item(
        Key={"skill_id": skill_id},
        UpdateExpression="SET #n = :n, description = :d, body = :b, updated_at = :u",
        ExpressionAttributeNames={"#n": "name"},
        ExpressionAttributeValues={":n": name, ":d": description, ":b": body, ":u": _now()},
        ConditionExpression="attribute_exists(skill_id)",
    )


def delete(skill_id):
    table().delete_item(Key={"skill_id": skill_id})
