"""NAI v9: バトラー（情報）。v10 で毎朝のお知らせに家計簿、v11 で出張を追加

- 設定（地域・路線・ニュースのキーワード・お知らせの時刻）を DynamoDB（nai-settings）に保存する
- 天気   : 気象庁の公開データ（キー不要）
- ニュース: Google ニュースの RSS（キー不要）
- 電車遅延: 公共交通オープンデータセンター（ODPT）。開発者登録のキーを Parameter Store に保存して使う
- 毎朝のお知らせ: 上の3つを集めて AI（Haiku）が文章にまとめ、画面とメール（SNS）に届ける
"""
import json
import os
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import boto3

import config
import household
import outing
import gcal
import todo

JST = timezone(timedelta(hours=9))
SETTINGS_TABLE = os.environ.get("NAI_SETTINGS_TABLE", "nai-settings")
ODPT_KEY_PARAM = os.environ.get("NAI_ODPT_KEY_PARAM", "/nai/odpt-key")
TOPIC_ARN = os.environ.get("NAI_BRIEFING_TOPIC_ARN", "")
SETTINGS_KEY = "butler"

DEFAULT_SETTINGS = {
    "area_code": "130000",
    "area_name": "東京都",
    "lines": [],
    "keywords": [],
    "notify_time": "06:30",
    "notify_enabled": False,
}

_db = None
_cache = {}


def _table():
    global _db
    if _db is None:
        _db = boto3.resource("dynamodb", region_name=config.REGION)
    return _db.Table(SETTINGS_TABLE)


def _get_json(url, timeout=8):
    req = urllib.request.Request(url, headers={"User-Agent": "NAI/1.0 (personal assistant)"})
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return json.load(res)


def _get_text(url, timeout=8):
    req = urllib.request.Request(url, headers={"User-Agent": "NAI/1.0 (personal assistant)"})
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return res.read()


# ---- 設定 ----

def get_settings():
    item = _table().get_item(Key={"key": SETTINGS_KEY}).get("Item") or {}
    settings = dict(DEFAULT_SETTINGS)
    for k in DEFAULT_SETTINGS:
        if k in item:
            settings[k] = item[k]
    settings["lines"] = list(settings["lines"])
    settings["keywords"] = list(settings["keywords"])
    settings["last_briefing"] = item.get("last_briefing")
    settings["last_sent_date"] = item.get("last_sent_date", "")
    return settings


def save_settings(values):
    # 項目名は #名前 で渡す（lines などは DynamoDB の予約語でそのまま書くとエラーになる）
    fields = ["area_code", "area_name", "lines", "keywords", "notify_time", "notify_enabled"]
    _table().update_item(
        Key={"key": SETTINGS_KEY},
        UpdateExpression="SET " + ", ".join(f"#{f} = :{f}" for f in fields),
        ExpressionAttributeNames={f"#{f}": f for f in fields},
        ExpressionAttributeValues={f":{f}": values[f] for f in fields},
    )


def save_briefing(text, sent_date=None):
    expr = "SET #b = :b"
    names = {"#b": "last_briefing"}
    vals = {":b": {"text": text, "created_at": datetime.now(JST).isoformat(timespec="minutes")}}
    if sent_date:
        expr += ", #d = :d"
        names["#d"] = "last_sent_date"
        vals[":d"] = sent_date
    _table().update_item(Key={"key": SETTINGS_KEY}, UpdateExpression=expr,
                         ExpressionAttributeNames=names, ExpressionAttributeValues=vals)


# ---- 天気（気象庁） ----

def areas():
    """天気予報の地域（都府県など）の一覧"""
    if "areas" not in _cache:
        data = _get_json("https://www.jma.go.jp/bosai/common/const/area.json")
        _cache["areas"] = sorted(
            ({"code": code, "name": v["name"]} for code, v in data["offices"].items()),
            key=lambda x: x["code"],
        )
    return _cache["areas"]


def _find_area(name, settings):
    if name:
        for a in areas():
            if name in a["name"] or a["name"].rstrip("都道府県") in name:
                return a["code"], a["name"]
    return settings["area_code"], settings["area_name"]


def weather(area_name="", settings=None):
    settings = settings or get_settings()
    code, name = _find_area(area_name, settings)
    data = _get_json(f"https://www.jma.go.jp/bosai/forecast/data/forecast/{code}.json")
    short = data[0]
    result = {"area": name, "publishing_office": short.get("publishingOffice", ""),
              "report_time": short.get("reportDatetime", ""), "forecasts": [], "rain_chance": [], "temperatures": []}
    ts = short["timeSeries"]
    # 天気（今日・明日・あさって）
    a0 = ts[0]["areas"][0]
    for t, w in zip(ts[0]["timeDefines"], a0.get("weathers", [])):
        result["forecasts"].append({"date": t[:10], "region": a0["area"]["name"], "weather": w.replace("　", " ")})
    # 降水確率（6時間ごと）
    if len(ts) > 1:
        a1 = ts[1]["areas"][0]
        for t, p in zip(ts[1]["timeDefines"], a1.get("pops", [])):
            if p != "":
                result["rain_chance"].append({"time": t[:16], "percent": p})
    # 気温
    if len(ts) > 2:
        a2 = ts[2]["areas"][0]
        for t, v in zip(ts[2]["timeDefines"], a2.get("temps", [])):
            result["temperatures"].append({"time": t[:16], "point": a2["area"]["name"], "celsius": v})
    return result


# ---- ニュース（Google ニュース RSS） ----

def news(keywords=None, settings=None, per_keyword=4):
    settings = settings or get_settings()
    keywords = [k for k in (keywords or settings["keywords"]) if k][:5]
    if not keywords:
        return {"note": "ニュースのキーワードが設定されていません。バトラー設定で登録してください。", "items": []}
    items, seen = [], set()
    for kw in keywords:
        url = "https://news.google.com/rss/search?" + urllib.parse.urlencode(
            {"q": kw + " when:2d", "hl": "ja", "gl": "JP", "ceid": "JP:ja"})
        try:
            root = ET.fromstring(_get_text(url))
        except Exception as e:
            items.append({"keyword": kw, "error": f"取得できませんでした（{e}）"})
            continue
        for it in root.iter("item"):
            title = (it.findtext("title") or "").strip()
            if not title or title in seen:
                continue
            seen.add(title)
            pub = it.findtext("pubDate") or ""
            try:
                pub = parsedate_to_datetime(pub).astimezone(JST).strftime("%m/%d %H:%M")
            except Exception:
                pass
            items.append({
                "keyword": kw, "title": title, "link": it.findtext("link") or "",
                "source": it.findtext("source") or "", "published": pub,
            })
            if sum(1 for x in items if x.get("keyword") == kw) >= per_keyword:
                break
    return {"keywords": keywords, "items": items}


# ---- 電車の運行情報（公共交通オープンデータセンター） ----

def _odpt_key():
    if "odpt_key" not in _cache:
        try:
            ssm = boto3.client("ssm", region_name=config.REGION)
            _cache["odpt_key"] = ssm.get_parameter(Name=ODPT_KEY_PARAM, WithDecryption=True)["Parameter"]["Value"]
        except Exception:
            _cache["odpt_key"] = ""
    return _cache["odpt_key"]


def odpt_ready():
    return bool(_odpt_key())


def _railway_titles(key):
    if "railways" not in _cache:
        data = _get_json("https://api.odpt.org/api/v4/odpt:Railway?" + urllib.parse.urlencode({"acl:consumerKey": key}),
                         timeout=15)
        _cache["railways"] = {
            r["owl:sameAs"]: (r.get("odpt:railwayTitle", {}) or {}).get("ja") or r.get("dc:title", "")
            for r in data
        }
    return _cache["railways"]


def trains(lines=None, settings=None):
    settings = settings or get_settings()
    key = _odpt_key()
    if not key:
        return {"error": "電車の運行情報は、公共交通オープンデータセンターのキーが未設定のため使えません。"}
    lines = [x for x in (lines or settings["lines"]) if x]
    info = _get_json("https://api.odpt.org/api/v4/odpt:TrainInformation?" +
                     urllib.parse.urlencode({"acl:consumerKey": key}), timeout=15)
    titles = _railway_titles(key)
    results = []
    for i in info:
        railway_id = i.get("odpt:railway", "")
        title = titles.get(railway_id) or railway_id.split(".")[-1]
        operator = i.get("odpt:operator", "").split(":")[-1]
        if lines and not any(x in title or x in operator for x in lines):
            continue
        text = (i.get("odpt:trainInformationText") or {}).get("ja", "")
        results.append({"line": title or operator, "operator": operator, "status": text,
                        "updated": (i.get("dc:date") or "")[:16]})
    note = ""
    if lines and not results:
        note = "登録した路線の情報が見つかりませんでした（データを提供していない鉄道会社の可能性があります）。"
    return {"lines": lines, "results": results[:30], "note": note}


# ---- 毎朝のお知らせ ----

def compose_briefing(bedrock):
    """天気・電車・ニュースを集めて、AI（Haiku）にお知らせの文章を書いてもらう。(文章, 料金 micro USD) を返す"""
    settings = get_settings()
    data = {}
    for name, fn in (("天気", weather), ("電車", trains), ("ニュース", news)):
        try:
            data[name] = fn(settings=settings)
        except Exception as e:
            data[name] = {"error": f"取得できませんでした（{e}）"}
    try:
        trips = []
        for t in outing.upcoming_trips(days=1):
            try:
                w = weather(t["area_name"], settings=settings)
            except Exception as e:
                w = {"error": f"取得できませんでした（{e}）"}
            trips.append({"予定": t, "行き先の天気": w})
        if trips:
            data["出張"] = trips
    except Exception as e:
        data["出張"] = {"error": f"取得できませんでした（{e}）"}
    try:  # v14：今日の予定（Google カレンダー）と、期限が近い TODO
        if gcal.ready():
            day = datetime.now(JST).strftime("%Y-%m-%d")
            data["今日の予定"] = gcal.list_events(day, day)
    except Exception as e:
        data["今日の予定"] = {"error": f"取得できませんでした（{e}）"}
    try:
        t = todo.brief()
        if t["overdue"] or t["soon"]:
            data["TODO"] = t
    except Exception as e:
        data["TODO"] = {"error": f"取得できませんでした（{e}）"}
    try:
        data["家計簿"] = household.brief()
    except Exception as e:
        data["家計簿"] = {"error": f"取得できませんでした（{e}）"}
    now = datetime.now(JST)
    today = now.strftime("%Y年%m月%d日") + "（" + "月火水木金土日"[now.weekday()] + "）"
    model = config.find_model(config.ROUTER_MODEL_ID)
    response = bedrock.converse(
        modelId=model["id"],
        system=[{"text": (
            "あなたは主人に仕える有能な執事（バトラー）です。集めた情報から、朝のお知らせを日本語で書いてください。\n"
            "- メールで読むので、Markdown の記号（# や ** や表）は使わず、ふつうの文字だけで書く\n"
            "- 最初に一言のあいさつ。続けて【今日の予定】【TODO】【出張】【天気】【電車】【ニュース】【家計簿】の順に、要点を短く\n"
            "- 天気は今日の天気・最高/最低気温・傘が要るか。電車は遅れや運休があるものだけ（なければ「平常どおり」）\n"
            "- ニュースは大事そうなものを最大5件、1件1〜2行で。最後にリンクを付ける\n"
            "- 今日の予定は時刻順に1行ずつ。なければ【今日の予定】は省く\n"
            "- TODO は期限切れを先に、次に期限が近いもの。なければ【TODO】は省く\n"
            "- 出張（今日か明日に出発・滞在中の予定）があれば、日程・行き先・行き先の天気と傘の要否を伝える。"
            "なければ【出張】は省く\n"
            "- 家計簿は今月の支出の合計と予算を1〜2行で。予算に近い・超えた分類があれば一言注意する。"
            "記録がなければ【家計簿】は省く\n"
            "- 取得できなかった情報は、その旨を一言だけ書く。情報にないことは書かない"
        )}],
        messages=[{"role": "user", "content": [{"text": f"今日は {today} です。\n\n" + json.dumps(data, ensure_ascii=False)}]}],
        inferenceConfig={"maxTokens": 1500},
    )
    text = "".join(b.get("text", "") for b in response["output"]["message"]["content"]).strip()
    usage = response.get("usage", {})
    cost = config.cost_micro_usd(model, usage.get("inputTokens", 0), usage.get("outputTokens", 0))
    return text, cost


def send_email(text):
    """お知らせをメール（SNS）で届ける。届け先は SNS のトピックに登録したメールアドレス"""
    if not TOPIC_ARN:
        return False
    boto3.client("sns", region_name=config.REGION).publish(
        TopicArn=TOPIC_ARN,
        Subject="NAI Morning Briefing " + datetime.now(JST).strftime("%Y-%m-%d"),
        Message=text,
    )
    return True
