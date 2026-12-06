"""テストの準備：src/web を読み込めるようにし、AWS には絶対につながないようにする"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src" / "web"))

# 本物の AWS に触れないように、偽の鍵を設定しておく
os.environ.setdefault("AWS_DEFAULT_REGION", "ap-northeast-1")
os.environ["AWS_ACCESS_KEY_ID"] = "testing"
os.environ["AWS_SECRET_ACCESS_KEY"] = "testing"
os.environ.pop("NAI_AUTH_ENABLED", None)
