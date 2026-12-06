"""NAI の設定ファイル

ここの値を書き換えると、使うモデルや AI への指示を変えられます。
"""

# AWS のリージョン（東京）
REGION = "ap-northeast-1"

# 使う Bedrock のモデル ID（推論プロファイル ID）
# Bedrock の画面の「推論プロファイル」から、jp. または global. で始まる
# Claude のモデルの ID をコピーして、" " の中に貼り付けてください。
# 例："jp.anthropic.claude-…"
MODEL_ID = "jp.anthropic.claude-sonnet-4-6"

# 画面に表示するモデルの名前（自由に付けてOK）
MODEL_NAME = "Claude Sonnet 4.6"

# AI への指示（システムプロンプト）
SYSTEM_PROMPT = (
    "あなたは NAI という名前の、親切なアシスタントです。"
    "日本語で、わかりやすく簡潔に答えてください。"
)

# 1回の回答の最大の長さ（トークン数）
MAX_TOKENS = 2000

# 1回の会話で送れる発言の最大数と、1つの発言の最大文字数（使いすぎ防止）
MAX_MESSAGES = 40
MAX_CHARS_PER_MESSAGE = 10000
