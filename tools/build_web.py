"""NAI 本体（src/web）を、AWS Lambda に送る zip ファイルにまとめる

使い方（nai フォルダで）:
    .venv\\Scripts\\python tools\\build_web.py
    sam deploy

Windows で zip を作ると、起動スクリプト（run.sh）の「実行してよい」という印（権限）が
消えてしまい、Lambda で起動できない。そこで、このプログラムで権限を付けた zip を作る。
"""
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "web"
BUILD = ROOT / ".build" / "web"
ZIP = ROOT / ".build" / "web.zip"

# zip に入れないもの
SKIP_NAMES = {"__pycache__", "requirements-local.txt"}


def main():
    print("1/3 前回の作業フォルダを片付けています…")
    shutil.rmtree(BUILD, ignore_errors=True)
    BUILD.mkdir(parents=True)

    print("2/3 Lambda（Linux）用の部品をダウンロードしています…")
    subprocess.run(
        [
            sys.executable, "-m", "pip", "install",
            "-r", str(SRC / "requirements.txt"),
            "--target", str(BUILD),
            "--platform", "manylinux2014_x86_64",
            "--implementation", "cp",
            "--python-version", "3.12",
            "--only-binary=:all:",
            "--upgrade", "--quiet",
        ],
        check=True,
    )

    print("3/3 zip ファイルを作っています…")
    ZIP.unlink(missing_ok=True)
    with zipfile.ZipFile(ZIP, "w", zipfile.ZIP_DEFLATED) as z:
        # 部品
        for path in sorted(BUILD.rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                rel = path.relative_to(BUILD).as_posix()
                executable = rel.startswith("bin/")
                add(z, rel, path.read_bytes(), executable)
        # NAI のプログラム
        for path in sorted(SRC.rglob("*")):
            if not path.is_file() or SKIP_NAMES & set(path.parts) or path.name in SKIP_NAMES:
                continue
            rel = path.relative_to(SRC).as_posix()
            data = path.read_bytes()
            if path.suffix == ".sh":
                data = data.replace(b"\r\n", b"\n")  # Windows の改行を Linux の改行に直す
            add(z, rel, data, executable=path.suffix == ".sh")

    size = ZIP.stat().st_size / 1024 / 1024
    print(f"完成：{ZIP.relative_to(ROOT)}（{size:.1f} MB）")
    print("続けて sam deploy を実行してください。")


def add(z, name, data, executable=False):
    """権限を付けて zip に1ファイル追加する（実行用は 755、それ以外は 644）"""
    info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
    info.external_attr = (0o100755 if executable else 0o100644) << 16
    info.compress_type = zipfile.ZIP_DEFLATED
    z.writestr(info, data)


if __name__ == "__main__":
    main()
