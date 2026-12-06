"""NAI v0: 「Hello」を返すだけの Lambda 関数（AWS との接続確認用）"""
from datetime import datetime, timedelta, timezone

JST = timezone(timedelta(hours=9))


def lambda_handler(event, context):
    now = datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S")
    html = f"""<!DOCTYPE html>
<html lang="ja">
<head><meta charset="utf-8"><title>NAI</title></head>
<body style="font-family: sans-serif; text-align: center; margin-top: 4em;">
  <h1>Hello, NAI!</h1>
  <p>AWS Lambda（東京リージョン）から返しています。</p>
  <p>現在時刻：{now}</p>
</body>
</html>"""
    return {
        "statusCode": 200,
        "headers": {"Content-Type": "text/html; charset=utf-8"},
        "body": html,
    }
