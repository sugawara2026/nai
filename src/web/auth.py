"""NAI v2: Cognito を使ったログイン機能

流れ:
  1. ログインしていない人が画面を開く → Cognito のログイン画面へ移動
  2. Cognito でログインする → /callback に戻ってくる
  3. NAI が Cognito に「本当にログインしたか」を直接問い合わせて確認する
  4. 確認できたら、ログイン済みであることを Cookie（改ざんできない形）に記録する

パスワードは NAI では扱わず、Cognito がすべて管理する。
不正なログインを防ぐため、PKCE（合言葉の仕組み）と state（なりすまし防止）を使う。
"""
import base64
import hashlib
import json
import os
import secrets
import time
import urllib.parse
import urllib.request
from functools import wraps

from flask import Blueprint, abort, jsonify, redirect, request, session

bp = Blueprint("auth", __name__)

# ログインの有効時間（秒）。この時間がたつと、もう一度ログインが必要になる
SESSION_SECONDS = 12 * 60 * 60

# 設定（AWS 上では Lambda の環境変数から読み込む）
COGNITO_DOMAIN = os.environ.get("NAI_COGNITO_DOMAIN", "")
CLIENT_ID_PARAM = os.environ.get("NAI_CLIENT_ID_PARAM", "")

_client_id = None


def auth_enabled():
    return os.environ.get("NAI_AUTH_ENABLED") == "1"


def client_id():
    """Cognito のアプリ ID を、AWS の Parameter Store から読み込む（1回だけ）"""
    global _client_id
    if _client_id is None:
        import boto3

        ssm = boto3.client("ssm")
        _client_id = ssm.get_parameter(Name=CLIENT_ID_PARAM)["Parameter"]["Value"]
    return _client_id


def base_url():
    """今開いている NAI の URL（https://〜.amazonaws.com）"""
    return f"https://{request.host}"


def is_logged_in():
    if not auth_enabled():
        return True
    expires = session.get("expires", 0)
    return bool(session.get("user")) and time.time() < expires


def login_required(view):
    """この印を付けた画面や API は、ログインしていないと使えない"""

    @wraps(view)
    def wrapper(*args, **kwargs):
        if is_logged_in():
            return view(*args, **kwargs)
        if request.path.startswith("/api/"):
            return jsonify(error="ログインが切れました。画面を再読み込みして、ログインし直してください。", login=True), 401
        return redirect("/login")

    return wrapper


def _b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


@bp.get("/login")
def login():
    """Cognito のログイン画面へ移動する"""
    if not auth_enabled():
        return redirect("/")
    verifier = secrets.token_urlsafe(64)
    state = secrets.token_urlsafe(24)
    session["pkce_verifier"] = verifier
    session["oauth_state"] = state
    params = {
        "client_id": client_id(),
        "response_type": "code",
        "scope": "openid email",
        "redirect_uri": base_url() + "/callback",
        "state": state,
        "code_challenge": _b64url(hashlib.sha256(verifier.encode()).digest()),
        "code_challenge_method": "S256",
    }
    return redirect(f"{COGNITO_DOMAIN}/oauth2/authorize?{urllib.parse.urlencode(params)}")


@bp.get("/callback")
def callback():
    """Cognito でログインしたあとに戻ってくる場所"""
    if not auth_enabled():
        return redirect("/")
    state = session.pop("oauth_state", None)
    verifier = session.pop("pkce_verifier", None)
    code = request.args.get("code")
    if not code or not state or request.args.get("state") != state or not verifier:
        abort(400)

    # Cognito に直接問い合わせて、ログインの結果（トークン）を受け取る
    body = urllib.parse.urlencode({
        "grant_type": "authorization_code",
        "client_id": client_id(),
        "code": code,
        "redirect_uri": base_url() + "/callback",
        "code_verifier": verifier,
    }).encode()
    req = urllib.request.Request(
        f"{COGNITO_DOMAIN}/oauth2/token",
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as res:
            tokens = json.load(res)
    except Exception:
        abort(400)

    # ID トークンの中身からメールアドレスを取り出す
    # （Cognito から直接、暗号化された通信で受け取ったものなので信頼できる）
    payload = tokens["id_token"].split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    if claims.get("aud") != client_id() or claims.get("token_use") != "id":
        abort(400)

    session.clear()
    session.permanent = True
    session["user"] = claims.get("email", "")
    session["expires"] = time.time() + SESSION_SECONDS
    return redirect("/")


@bp.get("/logout")
def logout():
    """ログアウトして、Cognito のログイン状態も消す"""
    session.clear()
    if not auth_enabled():
        return redirect("/")
    params = {"client_id": client_id(), "logout_uri": base_url() + "/"}
    return redirect(f"{COGNITO_DOMAIN}/logout?{urllib.parse.urlencode(params)}")
