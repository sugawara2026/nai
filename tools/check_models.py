"""このアカウントで使えるモデル（Claude・Qwen）を調べるプログラム

使い方（nai フォルダで）:
    .venv\\Scripts\\python tools\\check_models.py

各モデルに「こんにちは」と短く送ってみて、使えるかどうかを表示します。
（1モデルあたり 0.1 円にも満たない、ごく少額の料金がかかります）
"""
import boto3
from botocore.exceptions import BotoCoreError, ClientError

REGION = "ap-northeast-1"

# 調べるモデル（Bedrock の推論プロファイル ID）
CANDIDATES = [
    # Anthropic（Claude）
    "jp.anthropic.claude-sonnet-4-6",
    "jp.anthropic.claude-haiku-4-5-20251001-v1:0",
    "jp.anthropic.claude-opus-5-5",
    "global.anthropic.claude-sonnet-5-5",
    "jp.anthropic.claude-haiku-5-5",
    "jp.anthropic.claude-sonnet-5-5",
    # Claude 5 / 4.8 / 4.7（5.5 より前の世代）
    "jp.anthropic.claude-opus-4-6-v1",
    "global.anthropic.claude-opus-4-6-v1",
    "global.anthropic.claude-opus-5",
    "global.anthropic.claude-sonnet-5",
    "jp.anthropic.claude-opus-4-8",
    "jp.anthropic.claude-opus-4-7",
    "global.anthropic.claude-opus-4-7",
    # Amazon（Nova）
    "jp.amazon.nova-2-lite-v1:0",
    "apac.amazon.nova-pro-v1:0",
    "apac.amazon.nova-micro-v1:0",
    # OpenAI（オープンモデル）
    "openai.gpt-oss-120b-1:0",
    "openai.gpt-oss-20b-1:0",
    # DeepSeek / Mistral / Moonshot / Z.AI
    "deepseek.v3.2",
    "mistral.mistral-large-3-675b-instruct",
    "moonshotai.kimi-k2.5",
    "zai.glm-5",
    # Qwen
    "qwen.qwen3-235b-a22b-2507-v1:0",
    "qwen.qwen3-coder-480b-a35b-v1:0",
    "qwen.qwen3-coder-30b-a3b-v1:0",
]


def main():
    client = boto3.client("bedrock-runtime", region_name=REGION)
    print(f"リージョン: {REGION}\n")
    for model_id in CANDIDATES:
        try:
            client.converse(
                modelId=model_id,
                messages=[{"role": "user", "content": [{"text": "こんにちは"}]}],
                inferenceConfig={"maxTokens": 10},
            )
            print(f"○ 使える    {model_id}")
        except ClientError as e:
            err = e.response.get("Error", {})
            print(f"× 使えない  {model_id}")
            print(f"    理由: {err.get('Code', '')} {err.get('Message', '')[:120]}")
        except BotoCoreError as e:
            print(f"× 接続エラー {model_id}: {e}")
            print("    aws login をやり直してから、もう一度実行してください。")
            return


if __name__ == "__main__":
    main()
