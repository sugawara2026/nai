"""NAI v5: ファイルの保存（S3）と一覧（DynamoDB）

S3 のファイルの置き場所:
  uploads/<ファイルID>.<拡張子>  : アップロードしたファイル
  outputs/<ファイルID>.md        : AI の回答を保存したファイル
元のファイル名は DynamoDB（nai-files）に記録する。
"""
import os
import re
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone

import boto3
from botocore.config import Config

import config

JST = timezone(timedelta(hours=9))
FILES_TABLE = os.environ.get("NAI_FILES_TABLE", "nai-files")

# 1ファイルの最大サイズ（Lambda に送れる大きさの都合で 4MB まで）
MAX_BYTES = 4 * 1024 * 1024
# 画像は Claude が読める大きさの都合で 3.75MB まで
MAX_IMAGE_BYTES = int(3.75 * 1024 * 1024)
# 1回の発言に添付できる数
MAX_FILES_PER_MESSAGE = 5

# 使える拡張子 → （Claude に渡すときの種類, 形式）
ALLOWED = {
    "pdf": ("document", "pdf"),
    "txt": ("document", "txt"),
    "md": ("document", "md"),
    "csv": ("document", "csv"),
    "docx": ("document", "docx"),
    "xlsx": ("document", "xlsx"),
    "html": ("document", "html"),
    "png": ("image", "png"),
    "jpg": ("image", "jpeg"),
    "jpeg": ("image", "jpeg"),
    "gif": ("image", "gif"),
    "webp": ("image", "webp"),
}

_s3 = None
_db = None
_bucket = None


def s3():
    global _s3
    if _s3 is None:
        _s3 = boto3.client(
            "s3", region_name=config.REGION,
            config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
        )
    return _s3


def table():
    global _db
    if _db is None:
        _db = boto3.resource("dynamodb", region_name=config.REGION)
    return _db.Table(FILES_TABLE)


def bucket():
    """保存先のバケット名（nai-files-アカウントID）"""
    global _bucket
    if _bucket is None:
        _bucket = os.environ.get("NAI_BUCKET") or (
            "nai-files-" + boto3.client("sts").get_caller_identity()["Account"]
        )
    return _bucket


def extension(name):
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def check_upload(name, size):
    """アップロードしてよいファイルか確かめる。問題があればエラー文を返す"""
    ext = extension(name)
    if ext not in ALLOWED:
        return "この種類のファイルは使えません（PDF、テキスト、Markdown、CSV、Word、Excel、HTML、画像に対応）。"
    if size == 0:
        return "空のファイルは使えません。"
    if size > MAX_BYTES:
        return "ファイルが大きすぎます（4MB まで）。"
    if ALLOWED[ext][0] == "image" and size > MAX_IMAGE_BYTES:
        return "画像が大きすぎます（3.75MB まで）。"
    return None


def save(name, data, kind="upload", conversation_id=None):
    """ファイルを S3 に保存し、一覧（DynamoDB）に記録する"""
    file_id = uuid.uuid4().hex
    ext = extension(name)
    key = f"{'outputs' if kind == 'output' else 'uploads'}/{file_id}.{ext}"
    s3().put_object(Bucket=bucket(), Key=key, Body=data)
    item = {
        "file_id": file_id,
        "name": name[:200],
        "ext": ext,
        "size": len(data),
        "kind": kind,
        "s3_key": key,
        "created_at": datetime.now(JST).isoformat(timespec="seconds"),
    }
    if conversation_id:
        item["conversation_id"] = conversation_id
    table().put_item(Item=item)
    return public(item)


def public(item):
    """画面に渡す形にする"""
    return {
        "id": item["file_id"],
        "name": item["name"],
        "size": int(item.get("size", 0)),
        "kind": item.get("kind", "upload"),
        "created_at": item.get("created_at", ""),
    }


def get(file_id):
    return table().get_item(Key={"file_id": file_id}).get("Item")


def list_all():
    items, kwargs = [], {}
    while True:
        res = table().scan(**kwargs)
        items.extend(res.get("Items", []))
        if "LastEvaluatedKey" not in res:
            break
        kwargs["ExclusiveStartKey"] = res["LastEvaluatedKey"]
    items.sort(key=lambda x: x.get("created_at", ""), reverse=True)
    return [public(i) for i in items]


def delete(file_id):
    item = get(file_id)
    if not item:
        return False
    s3().delete_object(Bucket=bucket(), Key=item["s3_key"])
    table().delete_item(Key={"file_id": file_id})
    return True


def download_url(item):
    """5分間だけ使えるダウンロード用の URL を作る"""
    filename = urllib.parse.quote(item["name"])
    return s3().generate_presigned_url(
        "get_object",
        Params={
            "Bucket": bucket(),
            "Key": item["s3_key"],
            "ResponseContentDisposition": f"attachment; filename*=UTF-8''{filename}",
        },
        ExpiresIn=300,
    )


def read_bytes(item):
    """ファイルの中身を S3 から読む"""
    return s3().get_object(Bucket=bucket(), Key=item["s3_key"])["Body"].read()


def extract_text(item):
    """ファイルの中身を文字として取り出す（テキスト、Markdown、CSV、HTML、PDF）"""
    data = read_bytes(item)
    ext = item["ext"]
    if ext in ("txt", "md", "csv", "html"):
        return data.decode("utf-8", errors="replace")
    if ext == "pdf":
        import io

        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        text = "\n\n".join((page.extract_text() or "") for page in reader.pages)
        if not text.strip():
            raise ValueError("この PDF からは文字を取り出せませんでした（画像だけの PDF の可能性があります）。")
        return text
    raise ValueError(f"{ext} 形式は文字として読めません。")


def content_block(item, index):
    """Claude に渡す形（画像 or 文書）にする"""
    data = read_bytes(item)
    kind, fmt = ALLOWED[item["ext"]]
    if kind == "image":
        return {"image": {"format": fmt, "source": {"bytes": data}}}
    # 文書の名前は英数字などしか使えないので、番号＋元の名前の英数字部分にする
    safe = re.sub(r"[^A-Za-z0-9\-\(\)\[\] ]", "", item["name"].rsplit(".", 1)[0])
    safe = re.sub(r"\s+", " ", safe).strip()[:40]
    return {"document": {"format": fmt, "name": f"file{index} {safe}".strip(), "source": {"bytes": data}}}
