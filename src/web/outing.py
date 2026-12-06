"""NAI v11: バトラー（お出かけ・買い物）

探して比べるだけ。予約や購入はしない（リンクを渡して、主人が自分で行う）。

- グルメ : ホットペッパーグルメ Webサービス（リクルート）。キーは Parameter Store /nai/hotpepper-key
- 買い物 : 楽天市場 商品検索 API（楽天ウェブサービス）
- ホテル : 楽天トラベル キーワード検索 API（楽天ウェブサービス）
  楽天のキーは Parameter Store /nai/rakuten に JSON で保存する
  {"application_id": "...", "access_key": "pk_...", "referer": "https://<NAI の URL>/"}
  楽天は 2026年5月から、アプリに登録した Web サイトからの呼び出し（Referer）だけを受け付ける
- 経路 : Google マップの経路のリンクを作る（API は使わない）
- 出張 : 予定を nai-settings（key = "trips"）に保存し、毎朝のお知らせで行き先の天気を伝える
"""
import json
import os
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

import boto3

import config

JST = timezone(timedelta(hours=9))
SETTINGS_TABLE = os.environ.get("NAI_SETTINGS_TABLE", "nai-settings")
HOTPEPPER_KEY_PARAM = os.environ.get("NAI_HOTPEPPER_KEY_PARAM", "/nai/hotpepper-key")
RAKUTEN_KEY_PARAM = os.environ.get("NAI_RAKUTEN_KEY_PARAM", "/nai/rakuten")

HOTPEPPER_URL = "https://webservice.recruit.co.jp/hotpepper/gourmet/v1/"
RAKUTEN_ITEM_URL = "https://openapi.rakuten.co.jp/ichibams/api/IchibaItem/Search/20260701"
RAKUTEN_HOTEL_URL = "https://openapi.rakuten.co.jp/engine/api/Travel/KeywordHotelSearch/20260731"

CREDIT_HOTPEPPER = "Powered by ホットペッパーグルメ Webサービス"
CREDIT_RAKUTEN = "Supported by Rakuten Developers"

ITEM_SORTS = {
    "standard": "standard", "price_asc": "+itemPrice", "price_desc": "-itemPrice",
    "review_count": "-reviewCount", "review_average": "-reviewAverage",
}
MAX_TRIPS = 50

_cache = {}
_db = None


def _settings_table():
    global _db
    if _db is None:
        _db = boto3.resource("dynamodb", region_name=config.REGION)
    return _db.Table(SETTINGS_TABLE)


def _param(name, as_json=False):
    """Parameter Store から鍵を読む（なければ空）。Lambda が動いている間は覚えておく"""
    if name not in _cache:
        try:
            ssm = boto3.client("ssm", region_name=config.REGION)
            value = ssm.get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"]
            _cache[name] = json.loads(value) if as_json else value.strip()
        except Exception:
            _cache[name] = {} if as_json else ""
    return _cache[name]


def _get_json(url, headers=None, timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": "NAI/1.0", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return json.loads(res.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"HTTP {e.code}: {body}")


def _find_dicts(data, key):
    """入れ子の JSON から、key を持つ辞書をすべて集める（API の版で入れ子の形が違っても読めるように）"""
    found = []
    if isinstance(data, dict):
        if key in data:
            found.append(data)
        else:
            for v in data.values():
                found.extend(_find_dicts(v, key))
    elif isinstance(data, list):
        for v in data:
            found.extend(_find_dicts(v, key))
    return found


def status():
    """どの鍵が登録されているか（画面の案内用）"""
    rk = _param(RAKUTEN_KEY_PARAM, as_json=True)
    return {
        "hotpepper": bool(_param(HOTPEPPER_KEY_PARAM)),
        "rakuten": bool(rk.get("application_id") and rk.get("access_key")),
    }


# ---- グルメ（ホットペッパー） ----

def restaurants(keyword, count=10, private_room=False, lunch=False):
    key = _param(HOTPEPPER_KEY_PARAM)
    if not key:
        return {"error": "ホットペッパーのキーが未登録のため、お店を探せません（/nai/hotpepper-key）。"}
    keyword = str(keyword or "").strip()
    if not keyword:
        return {"error": "場所や料理のキーワードを指定してください（例：渋谷 焼肉）。"}
    params = {"key": key, "keyword": keyword, "format": "json", "count": max(1, min(int(count or 10), 20))}
    if private_room:
        params["private_room"] = 1
    if lunch:
        params["lunch"] = 1
    data = _get_json(HOTPEPPER_URL + "?" + urllib.parse.urlencode(params))
    results = data.get("results", {})
    if results.get("error"):
        return {"error": "ホットペッパー: " + "、".join(e.get("message", "") for e in results["error"])}
    shops = []
    for s in results.get("shop", []):
        shops.append({
            "name": s.get("name", ""),
            "genre": (s.get("genre") or {}).get("name", ""),
            "catch": s.get("catch", ""),
            "budget": (s.get("budget") or {}).get("average") or (s.get("budget") or {}).get("name", ""),
            "access": s.get("mobile_access") or s.get("access", ""),
            "address": s.get("address", ""),
            "open": s.get("open", ""),
            "close": s.get("close", ""),
            "private_room": s.get("private_room", ""),
            "non_smoking": s.get("non_smoking", ""),
            "url": (s.get("urls") or {}).get("pc", ""),
        })
    return {"keyword": keyword, "available": int(results.get("results_available", 0) or 0),
            "shops": shops, "credit": CREDIT_HOTPEPPER}


# ---- 楽天（商品・ホテル） ----

def _rakuten(url, params):
    rk = _param(RAKUTEN_KEY_PARAM, as_json=True)
    if not (rk.get("application_id") and rk.get("access_key")):
        raise RuntimeError("楽天のキーが未登録です（/nai/rakuten）。")
    query = {"applicationId": rk["application_id"], "format": "json", "formatVersion": 2, **params}
    headers = {"accessKey": rk["access_key"]}
    if rk.get("referer"):
        headers["Referer"] = rk["referer"]
    return _get_json(url + "?" + urllib.parse.urlencode(query), headers=headers)


def products(keyword, sort="standard", min_price=None, max_price=None, hits=10):
    keyword = str(keyword or "").strip()
    if len(keyword) < 2:
        return {"error": "商品のキーワードを2文字以上で指定してください。"}
    params = {"keyword": keyword, "hits": max(1, min(int(hits or 10), 30)),
              "sort": ITEM_SORTS.get(sort, "standard"), "availability": 1}
    if min_price:
        params["minPrice"] = int(min_price)
    if max_price:
        params["maxPrice"] = int(max_price)
    try:
        data = _rakuten(RAKUTEN_ITEM_URL, params)
    except RuntimeError as e:
        return {"error": str(e)}
    items = []
    for it in _find_dicts(data, "itemName")[: params["hits"]]:
        items.append({
            "name": str(it.get("itemName", ""))[:120],
            "price": it.get("itemPrice"),
            "shop": it.get("shopName", ""),
            "review_average": it.get("reviewAverage"),
            "review_count": it.get("reviewCount"),
            "point_rate": it.get("pointRate"),
            "free_shipping": it.get("postageFlag") == 0,
            "url": it.get("itemUrl", ""),
        })
    return {"keyword": keyword, "sort": sort, "items": items, "credit": CREDIT_RAKUTEN}


def hotels(keyword, sort="standard", hits=10):
    keyword = str(keyword or "").strip()
    if len(keyword) < 2:
        return {"error": "ホテルを探す場所やキーワードを2文字以上で指定してください（例：大阪 梅田）。"}
    params = {"keyword": keyword, "hits": max(1, min(int(hits or 10), 30)), "datumType": 1,
              "sort": "+roomCharge" if sort == "price_asc" else "standard"}
    try:
        data = _rakuten(RAKUTEN_HOTEL_URL, params)
    except RuntimeError as e:
        return {"error": str(e)}
    result = []
    for h in _find_dicts(data, "hotelName")[: params["hits"]]:
        result.append({
            "name": h.get("hotelName", ""),
            "min_charge": h.get("hotelMinCharge"),
            "review_average": h.get("reviewAverage"),
            "review_count": h.get("reviewCount"),
            "address": f"{h.get('address1', '')}{h.get('address2', '')}",
            "nearest_station": h.get("nearestStation", ""),
            "access": str(h.get("access", ""))[:150],
            "url": h.get("hotelInformationUrl", ""),
        })
    return {"keyword": keyword, "hotels": result, "credit": CREDIT_RAKUTEN,
            "note": "料金は1部屋1泊の最安値の目安です。空室と正確な料金はリンク先で確かめてください。"}


# ---- 経路（Google マップのリンク） ----

def route_link(origin, destination, arrive_by=""):
    origin, destination = str(origin or "").strip(), str(destination or "").strip()
    if not origin or not destination:
        return {"error": "出発地と目的地を指定してください。"}
    params = {"api": 1, "origin": origin, "destination": destination, "travelmode": "transit"}
    return {
        "origin": origin, "destination": destination,
        "google_maps": "https://www.google.com/maps/dir/?" + urllib.parse.urlencode(params),
        "note": "リンク先で出発・到着の時刻を指定して、乗換を確かめてください。"
                + (f"（{arrive_by} までに着く経路を選んでください）" if arrive_by else ""),
    }


# ---- 出張の予定 ----

def _check_date(value, name):
    try:
        return datetime.strptime(str(value).replace("/", "-"), "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        raise ValueError(f"{name}は 2026-12-10 のような形で指定してください。")


def list_trips(include_past=False):
    item = _settings_table().get_item(Key={"key": "trips"}).get("Item") or {}
    trips = sorted(item.get("trips", []), key=lambda t: t["start"])
    if not include_past:
        today = datetime.now(JST).strftime("%Y-%m-%d")
        trips = [t for t in trips if t["end"] >= today]
    return trips


def _save_trips(trips):
    _settings_table().put_item(Item={"key": "trips", "trips": trips})


def add_trip(start, end, area_name, place="", note=""):
    """出張を登録する。area_name は天気予報の地域（都道府県）"""
    import butler  # butler が outing を使うので、ここで読み込む（循環を避ける）
    start = _check_date(start, "出発日")
    end = _check_date(end or start, "帰着日")
    if end < start:
        raise ValueError("帰着日は出発日より後にしてください。")
    area = next((a for a in butler.areas() if area_name and (area_name in a["name"]
                 or a["name"].rstrip("都道府県") in area_name)), None)
    if not area:
        raise ValueError("行き先の都道府県がわかりません（例：大阪府）。")
    trips = list_trips(include_past=True)
    # 古い予定（帰着から30日以上前）は片付ける
    old = (datetime.now(JST) - timedelta(days=30)).strftime("%Y-%m-%d")
    trips = [t for t in trips if t["end"] >= old]
    if len(trips) >= MAX_TRIPS:
        raise ValueError("出張の予定が多すぎます（50件まで）。")
    trip = {"id": uuid.uuid4().hex[:12], "start": start, "end": end, "area_code": area["code"],
            "area_name": area["name"], "place": str(place or "").strip()[:50], "note": str(note or "").strip()[:200]}
    trips.append(trip)
    _save_trips(trips)
    return trip


def delete_trip(trip_id):
    trips = list_trips(include_past=True)
    left = [t for t in trips if t["id"] != trip_id]
    _save_trips(left)
    return len(left) != len(trips)


def upcoming_trips(days=1):
    """今日から days 日後までに始まる・続いている出張（毎朝のお知らせ用）"""
    today = datetime.now(JST).date()
    limit = (today + timedelta(days=days)).strftime("%Y-%m-%d")
    return [t for t in list_trips() if t["start"] <= limit]
