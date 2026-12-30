"""NAI で使えるモデルを、まとめて確認するプログラム（2026-12-30 版）

使い方（nai フォルダで）:
    .venv\\Scripts\\python tools\\check_models_all.py

各モデルに「こんにちは」と短く送り、使えるかどうかを表示します。
AWS の設定は何も変えません。料金は全部で 10 円前後が目安です。
結果は、このファイルと同じフォルダの check_result.txt にも保存します。
"""
import re
from pathlib import Path

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

REGION = "ap-northeast-1"
RESULT_FILE = Path(__file__).with_name("check_result.txt")

# (会社, 名前, ID)
MODELS = [
    ("Claude", "Fable 5.2", "global.anthropic.claude-fable-5-2"),
    ("Claude", "Opus 5.6", "global.anthropic.claude-opus-5-6"),
    ("Claude", "Sonnet 5.6", "global.anthropic.claude-sonnet-5-6"),
    ("Claude", "Opus 5.5（国内）", "jp.anthropic.claude-opus-5-5"),
    ("Claude", "Sonnet 5.5（国内）", "jp.anthropic.claude-sonnet-5-5"),
    ("Claude", "Sonnet 5.5", "global.anthropic.claude-sonnet-5-5"),
    ("Claude", "Haiku 5.5（国内）", "jp.anthropic.claude-haiku-5-5"),
    ("Claude", "Haiku 5.5", "global.anthropic.claude-haiku-5-5"),
    ("Claude", "Opus 5", "global.anthropic.claude-opus-5"),
    ("Claude", "Sonnet 5", "global.anthropic.claude-sonnet-5"),
    ("Claude", "Opus 4.8（国内）", "jp.anthropic.claude-opus-4-8"),
    ("Claude", "Opus 4.7（国内）", "jp.anthropic.claude-opus-4-7"),
    ("Claude", "Opus 4.6", "global.anthropic.claude-opus-4-6-v1"),
    ("Claude", "Sonnet 4.6（国内）", "jp.anthropic.claude-sonnet-4-6"),
    ("Claude", "Haiku 4.5（国内）", "jp.anthropic.claude-haiku-4-5-20251001-v1:0"),
    ("OpenAI", "GPT-6.3 Astra", "global.openai.gpt-6.3-astra"),
    ("OpenAI", "GPT-6.2 Astra", "global.openai.gpt-6.2-astra"),
    ("OpenAI", "GPT-6.2 Sol", "global.openai.gpt-6.2-sol"),
    ("OpenAI", "GPT-6.1 Terra", "global.openai.gpt-6.1-terra"),
    ("OpenAI", "GPT-6 Luna", "global.openai.gpt-6-luna"),
    ("OpenAI", "gpt-oss 120B", "openai.gpt-oss-120b-1:0"),
    ("OpenAI", "gpt-oss 20B", "openai.gpt-oss-20b-1:0"),
    ("Amazon", "Nova 2 Lite（国内）", "jp.amazon.nova-2-lite-v1:0"),
    ("Amazon", "Nova Pro", "apac.amazon.nova-pro-v1:0"),
    ("Amazon", "Nova Micro", "apac.amazon.nova-micro-v1:0"),
    ("その他", "DeepSeek V3.2", "deepseek.v3.2"),
    ("その他", "Mistral Large 3", "mistral.mistral-large-3-675b-instruct"),
    ("その他", "Kimi K2.5", "moonshotai.kimi-k2.5"),
    ("その他", "GLM-5", "zai.glm-5"),
    ("その他", "Qwen3 235B", "qwen.qwen3-235b-a22b-2507-v1:0"),
    ("その他", "Qwen3 Coder 480B", "qwen.qwen3-coder-480b-a35b-v1:0"),
    ("その他", "Qwen3 Coder 30B", "qwen.qwen3-coder-30b-a3b-v1:0"),
]

LOGIN_CODES = {"ExpiredTokenException", "ExpiredToken", "UnrecognizedClientException",
               "InvalidSignatureException"}
BUSY_CODES = {"ThrottlingException", "ServiceUnavailableException", "InternalServerException",
              "ModelNotReadyException", "ModelTimeoutException"}


class LoginError(Exception):
    pass


def check(client, model_id):
    """(記号, 理由) を返す。○=使える ×=使えない △=今回は判定できず"""
    try:
        client.converse(
            modelId=model_id,
            messages=[{"role": "user", "content": [{"text": "こんにちは"}]}],
            inferenceConfig={"maxTokens": 100},
        )
        return "○", ""
    except ClientError as e:
        err = e.response.get("Error", {})
        code = err.get("Code", "")
        # 12桁の数字（AWS アカウント番号）は伏せる
        text = re.sub(r"\d{12}", "************", f"{code} {err.get('Message', '')}")[:300]
        if code in LOGIN_CODES:
            raise LoginError(text)
        return ("△" if code in BUSY_CODES else "×"), text


def main():
    client = boto3.client(
        "bedrock-runtime", region_name=REGION,
        config=Config(read_timeout=90, retries={"max_attempts": 3, "mode": "standard"}),
    )
    lines = []

    def out(text=""):
        print(text, flush=True)
        lines.append(text)

    out(f"リージョン: {REGION}　○=使える　×=使えない　△=混雑などで判定できず")
    count = {"○": 0, "×": 0, "△": 0}
    company = None
    for maker, name, model_id in MODELS:
        if maker != company:
            out(f"\n[{maker}]")
            company = maker
        try:
            mark, reason = check(client, model_id)
        except (LoginError, BotoCoreError) as e:
            if isinstance(e, BotoCoreError) and "timeout" in type(e).__name__.lower():
                mark, reason = "△", "時間切れ"
            else:
                out(f"\n中断しました: {e}")
                out("aws login をやり直してから、もう一度実行してください。")
                break
        count[mark] += 1
        out(f"{mark} {name}  ({model_id})")
        if reason:
            out(f"    理由: {reason}")
    else:
        out(f"\n合計: ○ {count['○']}　× {count['×']}　△ {count['△']}")
    RESULT_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\n結果を保存しました: {RESULT_FILE}")


if __name__ == "__main__":
    main()
