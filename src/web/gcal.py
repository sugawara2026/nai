"""NAI v14: バトラーのスケジュール（Google カレンダーとつなぐ）

Google の「サービスアカウント」（NAI 専用のロボット用アカウント）で Google カレンダー API を使う。
部長は、自分の Google カレンダーを、サービスアカウントのメールアドレスに「予定の変更権限」つきで共有しておく。
- サービスアカウントの鍵（JSON）は Parameter Store の /nai/google-calendar-key（SecureString）
- 使うカレンダーの ID（ふつうは自分の Gmail アドレス）は /nai/google-calendar-id
時刻は日本時間（Asia/Tokyo）で扱う。
"""
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import boto3

import config

JST = timezone(timedelta(hours=9))
KEY_PARAM = os.environ.get("NAI_GCAL_KEY_PARAM", "/nai/google-calendar-key")
ID_PARAM = os.environ.get("NAI_GCAL_ID_PARAM", "/nai/google-calendar-id")
SCOPE = "https://www.googleapis.com/auth/calendar.events"
API = "https://www.googleapis.com/calendar/v3"

_cache = {"token": "", "exp": 0}
_params = {}


def _param(name, decrypt=False):
    if name not in _params:
        try:
            ssm = boto3.client("ssm", region_name=config.REGION)
            _params[name] = ssm.get_parameter(Name=name, WithDecryption=decrypt)["Parameter"]["Value"].strip()
        except Exception:
            _params[name] = ""
    return _params[name]


def ready():
    return bool(_param(KEY_PARAM, True) and _param(ID_PARAM))


def service_account_email():
    try:
        return json.loads(_param(KEY_PARAM, True)).get("client_email", "")
    except (json.JSONDecodeError, TypeError):
        return ""


def _token():
    """サービスアカウントの鍵で署名して、1時間使えるアクセストークンをもらう"""
    if _cache["token"] and _cache["exp"] > time.time() + 60:
        return _cache["token"]
    from google.auth import crypt, jwt  # google-auth（requirements.txt）
    info = json.loads(_param(KEY_PARAM, True))
    now = int(time.time())
    assertion = jwt.encode(crypt.RSASigner.from_service_account_info(info), {
        "iss": info["client_email"], "scope": SCOPE, "aud": info.get("token_uri", "https://oauth2.googleapis.com/token"),
        "iat": now, "exp": now + 3600,
    })
    body = urllib.parse.urlencode({"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                                   "assertion": assertion.decode() if isinstance(assertion, bytes) else assertion}).encode()
    req = urllib.request.Request(info.get("token_uri", "https://oauth2.googleapis.com/token"), data=body,
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=10) as res:
        data = json.loads(res.read())
    _cache.update(token=data["access_token"], exp=now + int(data.get("expires_in", 3600)))
    return _cache["token"]


def _call(method, path, params=None, body=None):
    if not ready():
        raise RuntimeError("Google カレンダーが未接続です（/nai/google-calendar-key と /nai/google-calendar-id）。")
    url = f"{API}{path}" + ("?" + urllib.parse.urlencode(params) if params else "")
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {_token()}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as res:
            raw = res.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        if e.code in (403, 404):
            raise RuntimeError("Google カレンダーに入れません。カレンダーを、サービスアカウントのメールアドレスに"
                               f"「予定の変更権限」で共有しているか確かめてください。（{e.code}）")
        raise RuntimeError(f"Google カレンダーのエラー（{e.code}）：{detail}")


def _cal():
    return "/calendars/" + urllib.parse.quote(_param(ID_PARAM), safe="")


def _parse_dt(text):
    """「2026-12-09 10:00」「2026-12-09T10:00」「2026-12-09」を読む。(日時, 終日か) を返す"""
    text = str(text or "").strip().replace("/", "-").replace("T", " ")
    for fmt, all_day in (("%Y-%m-%d %H:%M", False), ("%Y-%m-%d %H:%M:%S", False), ("%Y-%m-%d", True)):
        try:
            return datetime.strptime(text[:19] if not all_day else text[:10], fmt).replace(tzinfo=JST), all_day
        except ValueError:
            continue
    raise ValueError("日時は 2026-12-09 10:00 のような形で指定してください（終日なら 2026-12-09）。")


def _public(e):
    start, end = e.get("start", {}), e.get("end", {})
    all_day = "date" in start
    if all_day:
        s, en = start["date"], (datetime.strptime(end.get("date", start["date"]), "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
    else:
        s = datetime.fromisoformat(start.get("dateTime")).astimezone(JST).strftime("%Y-%m-%d %H:%M")
        en = datetime.fromisoformat(end.get("dateTime", start.get("dateTime"))).astimezone(JST).strftime("%Y-%m-%d %H:%M")
    return {"id": e.get("id", ""), "title": e.get("summary", "（無題）"), "start": s, "end": en, "all_day": all_day,
            "location": e.get("location", ""), "memo": e.get("description", "")[:500], "link": e.get("htmlLink", "")}


def list_events(start_date, end_date, limit=250):
    """start_date〜end_date（どちらも YYYY-MM-DD、end を含む）の予定"""
    t0 = datetime.strptime(start_date, "%Y-%m-%d").replace(tzinfo=JST)
    t1 = datetime.strptime(end_date, "%Y-%m-%d").replace(tzinfo=JST) + timedelta(days=1)
    data = _call("GET", _cal() + "/events", {
        "timeMin": t0.isoformat(), "timeMax": t1.isoformat(), "singleEvents": "true", "orderBy": "startTime",
        "maxResults": limit, "timeZone": "Asia/Tokyo"})
    return [_public(e) for e in data.get("items", []) if e.get("status") != "cancelled"]


def add_event(title, start, end="", location="", memo=""):
    title = str(title or "").strip()[:200]
    if not title:
        raise ValueError("予定の名前を入れてください。")
    s, all_day = _parse_dt(start)
    if end:
        e, _ = _parse_dt(end)
    else:
        e = s + (timedelta(days=1) if all_day else timedelta(hours=1))
    if e < s:
        raise ValueError("終わりは、始まりより後にしてください。")
    if all_day:
        if e == s:
            e = s + timedelta(days=1)
        elif end:
            e = e + timedelta(days=1)  # Google の終日予定は「終わりの次の日」を書く
        body = {"start": {"date": s.strftime("%Y-%m-%d")}, "end": {"date": e.strftime("%Y-%m-%d")}}
    else:
        body = {"start": {"dateTime": s.isoformat(), "timeZone": "Asia/Tokyo"},
                "end": {"dateTime": e.isoformat(), "timeZone": "Asia/Tokyo"}}
    body.update({"summary": title, "location": str(location or "")[:200], "description": str(memo or "")[:2000]})
    return _public(_call("POST", _cal() + "/events", body=body))


def delete_event(event_id):
    _call("DELETE", _cal() + "/events/" + urllib.parse.quote(str(event_id), safe=""))
    return True
