"""NAI v7: エージェント（DynamoDB: nai-agents）

エージェントは「名前」「説明」「役割（指示文）」「使うモデル」「使える道具」を持つ。
"""
import os
import uuid
from datetime import datetime, timedelta, timezone

import boto3

import config

JST = timezone(timedelta(hours=9))
AGENTS_TABLE = os.environ.get("NAI_AGENTS_TABLE", "nai-agents")

MAX_NAME = 30
MAX_DESCRIPTION = 200
MAX_INSTRUCTIONS = 4000
MAX_SKILLS = 20
MAX_KNOWLEDGE = 30

_db = None


def table():
    global _db
    if _db is None:
        _db = boto3.resource("dynamodb", region_name=config.REGION)
    return _db.Table(AGENTS_TABLE)


def _now():
    return datetime.now(JST).isoformat(timespec="seconds")


def public(item):
    return {
        "id": item["agent_id"],
        "name": item.get("name", ""),
        "description": item.get("description", ""),
        "instructions": item.get("instructions", ""),
        "model_id": item.get("model_id", ""),
        "tools": list(item.get("tools", [])),
        "skills": list(item.get("skills", [])),
        "knowledge": list(item.get("knowledge", [])),
        "updated_at": item.get("updated_at", ""),
    }


def get(agent_id):
    return table().get_item(Key={"agent_id": agent_id}).get("Item")


def list_all():
    return [public(i) for i in list_items()]


def list_items():
    """保存されている形のまま、全部のエージェントを返す（名前順）"""
    items, kwargs = [], {}
    while True:
        res = table().scan(**kwargs)
        items.extend(res.get("Items", []))
        if "LastEvaluatedKey" not in res:
            break
        kwargs["ExclusiveStartKey"] = res["LastEvaluatedKey"]
    items.sort(key=lambda x: x.get("name", ""))
    return items


def create(name, description, instructions, model_id, tools, skills=None, knowledge=None):
    now = _now()
    item = {
        "agent_id": uuid.uuid4().hex,
        "name": name,
        "description": description,
        "instructions": instructions,
        "model_id": model_id,
        "tools": list(tools),
        "skills": list(skills or []),
        "knowledge": list(knowledge or []),
        "created_at": now,
        "updated_at": now,
    }
    table().put_item(Item=item)
    return public(item)


def update(agent_id, name, description, instructions, model_id, tools, skills=None, knowledge=None):
    table().update_item(
        Key={"agent_id": agent_id},
        UpdateExpression="SET #n = :n, description = :d, instructions = :i, model_id = :m, tools = :t, "
                         "skills = :s, knowledge = :k, updated_at = :u",
        ExpressionAttributeNames={"#n": "name"},
        ExpressionAttributeValues={
            ":n": name, ":d": description, ":i": instructions, ":m": model_id, ":t": list(tools),
            ":s": list(skills or []), ":k": list(knowledge or []), ":u": _now(),
        },
        ConditionExpression="attribute_exists(agent_id)",
    )


def delete(agent_id):
    table().delete_item(Key={"agent_id": agent_id})
