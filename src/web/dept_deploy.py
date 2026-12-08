"""NAI v13: AIデジタル部（D5：完成したアプリを、部専用の AWS アカウントにデプロイする）

- 部長が「🚀 デプロイ」を押すと、成果物を zip にして S3 に置き、CodeBuild（nai-dept-build）を動かす
- CodeBuild の中では nai_build_script.py が、テスト → GitHub の非公開リポジトリに保存 → sam deploy を行う
  部のアカウント（新しい登録方式では「部のプロジェクト」）には、deploy/dept-target-role.yaml で作った
  役割 nai-dept-deploy を借りて入る（NAI のビルド係の役割からしか借りられない）
- 終わると EventBridge が作業係（dept_work.lambda_handler）を起こし、handle_build() が結果を案件に書く
- 「🗑 アプリを片付ける」では、同じ CodeBuild でスタックを消す（GitHub のリポジトリは残す）
- テストが通らなかったら、白石さんに直してもらうか（fix_from_tests）、テストを飛ばしてデプロイできる
"""
import io
import json
import os
import re
import zipfile
from datetime import datetime, timedelta, timezone

import boto3

import config
import dept_projects as dp
import files

JST = timezone(timedelta(hours=9))
BUILD_PROJECT = os.environ.get("NAI_DEPT_BUILD_PROJECT", "nai-dept-build")
ACCOUNT_PARAM = os.environ.get("NAI_DEPT_ACCOUNT_PARAM", "/nai/dept-account-id")
TOKEN_PARAM = "/nai/github-token"
TARGET_ROLE_NAME = "nai-dept-deploy"
SCRIPT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "nai_build_script.py")

DEPLOY_STATES = {
    "": "未デプロイ", "queued": "準備中", "running": "デプロイ中", "ok": "公開中", "failed": "失敗",
    "tests_failed": "テスト失敗", "deleting": "片付け中", "deleted": "片付け済み",
}


def _now():
    return datetime.now(JST).isoformat(timespec="seconds")


def dept_account_id():
    try:
        value = boto3.client("ssm", region_name=config.REGION).get_parameter(Name=ACCOUNT_PARAM)["Parameter"]["Value"]
        return value.strip() if value.strip().isdigit() and len(value.strip()) == 12 else ""
    except Exception:
        return ""


def names(project_id):
    short = project_id[:8]
    return {"stack": f"dept-{short}", "repo": f"nai-dept-{short}"}


def _source_zip(item):
    """CodeBuild に渡す zip：_nai_build.py と app/（下書きは入れない）"""
    from dept_work import read_artifact
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        with open(SCRIPT_PATH, encoding="utf-8") as f:
            z.writestr("_nai_build.py", f.read())
        for path in sorted(item.get("artifacts") or {}):
            if not path.startswith("drafts/"):
                z.writestr("app/" + path, read_artifact(item["project_id"], path))
        z.writestr("app/.gitignore", ".aws-sam/\n__pycache__/\n*.pyc\n")
    return buf.getvalue()


def start(project_id, mode="deploy", skip_tests=False):
    """デプロイ（mode=deploy）か片付け（mode=delete）を始める"""
    item = dp.get(project_id)
    if not item:
        raise ValueError("その案件は見つかりません。")
    if item["status"] != "完了":
        raise ValueError("デプロイできるのは、完成した案件だけです。")
    state = (item.get("deploy") or {}).get("state", "")
    if state in ("queued", "running", "deleting"):
        raise ValueError("いま作業中です。終わるまでお待ちください。")
    if mode == "delete" and state not in ("ok", "failed"):
        raise ValueError("片付けるアプリがありません。")
    account = dept_account_id()
    if not account:
        raise ValueError("部専用の AWS アカウントが未登録です（Parameter Store の /nai/dept-account-id）。")
    n = names(project_id)
    key = f"dept/{project_id}/_build/source.zip"
    result_key = f"dept/{project_id}/_build/result.json"
    s3 = files.s3()
    s3.put_object(Bucket=files.bucket(), Key=key, Body=_source_zip(item))
    s3.delete_object(Bucket=files.bucket(), Key=result_key)
    env = {
        "MODE": mode, "PROJECT_ID": project_id, "STACK_NAME": n["stack"], "REPO_NAME": n["repo"],
        "TARGET_ROLE_ARN": f"arn:aws:iam::{account}:role/{TARGET_ROLE_NAME}",
        "TOKEN_PARAM": TOKEN_PARAM, "RESULT_BUCKET": files.bucket(), "RESULT_KEY": result_key,
        "SRC_S3": f"s3://{files.bucket()}/{key}", "SKIP_TESTS": "1" if skip_tests else "0",
    }
    build = boto3.client("codebuild", region_name=config.REGION).start_build(
        projectName=BUILD_PROJECT,
        environmentVariablesOverride=[{"name": k, "value": v, "type": "PLAINTEXT"} for k, v in env.items()],
    )["build"]
    deploy = dict(item.get("deploy") or {})
    deploy.update({"state": "deleting" if mode == "delete" else "running", "build_id": build["id"],
                   "started_at": _now(), "log": ""})
    dp.update_fields(project_id, {"deploy": deploy})
    if mode == "delete":
        dp.append_history(project_id, "", "部長", "アプリを片付けてください。")
    else:
        dp.append_history(project_id, "", "部長", "デプロイしてください。" + ("（テストは飛ばす）" if skip_tests else ""))
    return dp.get(project_id)


def handle_build(event):
    """CodeBuild が終わったとき（EventBridge から）。結果を案件に書いてメールで知らせる"""
    detail = event.get("detail", {})
    env = {e["name"]: e["value"] for e in
           detail.get("additional-information", {}).get("environment", {}).get("environment-variables", [])}
    project_id, mode = env.get("PROJECT_ID", ""), env.get("MODE", "deploy")
    item = dp.get(project_id) if project_id else None
    if not item:
        return {"skipped": True}
    try:
        obj = files.s3().get_object(Bucket=files.bucket(), Key=f"dept/{project_id}/_build/result.json")
        result = json.loads(obj["Body"].read())
    except Exception:
        result = {"error": f"CodeBuild が最後まで動きませんでした（{detail.get('build-status', '')}）。"}
    deploy = dict(item.get("deploy") or {})
    deploy["finished_at"] = _now()
    deploy["log"] = str(result.get("log", ""))[-2500:]
    if result.get("github", "").startswith("https://"):
        deploy["repo_url"] = result["github"]
    mamoru, coco = "m07", "m08"
    if mode == "delete":
        if result.get("deploy") == "deleted":
            deploy.update({"state": "deleted", "app_url": ""})
            dp.append_history(project_id, mamoru, "大地 守", "アプリを片付けました。これで月の料金はかかりません。")
        else:
            deploy["state"] = "failed"
            dp.append_history(project_id, mamoru, "大地 守", f"片付けに失敗しました。{result.get('error', '')}")
    elif result.get("tests") == "failed":
        deploy["state"] = "tests_failed"
        dp.append_history(project_id, coco, "桃井 ココ",
                          "テスト、通りませんでした！デプロイは止めてあります。"
                          "「🔧 直してもらう」で白石さんに直してもらうか、「テストを飛ばしてデプロイ」を選んでください。")
    elif result.get("deploy") == "ok":
        if result.get("requirements_added"):
            dp.append_history(project_id, mamoru, "大地 守",
                              "backend/requirements.txt がなかったので、使っている部品（"
                              + "、".join(result["requirements_added"]) + "）を一覧にして入れておきました。")
        outputs = result.get("outputs", {})
        url = outputs.get("AppUrl") or next((v for v in outputs.values() if str(v).startswith("https://")), "")
        deploy.update({"state": "ok", "app_url": url, "outputs": outputs})
        github = result.get("github", "")
        note = f"\nGitHub（非公開）：{github}" if github.startswith("https://") else (f"\nGitHub：{github}" if github else "")
        dp.append_history(project_id, mamoru, "大地 守",
                          f"デプロイしました！部専用のアカウントで動いています。\nURL：{url or '（出力に見つかりません）'}{note}")
    else:
        deploy["state"] = "failed"
        dp.append_history(project_id, mamoru, "大地 守",
                          "デプロイに失敗しました。ログの最後を見て、直すところを相談させてください。"
                          + (f"\n{result['error']}" if result.get("error") else ""))
    dp.update_fields(project_id, {"deploy": deploy})
    state = DEPLOY_STATES.get(deploy["state"], deploy["state"])
    text = f"デプロイの結果：{state}"
    if deploy.get("app_url"):
        text += f"\nURL：{deploy['app_url']}"
    if deploy.get("repo_url"):
        text += f"\nGitHub：{deploy['repo_url']}"
    try:
        dp.notify("deploy " + deploy["state"], f"案件「{item['title']}」\n\n{text}")
    except Exception:
        pass
    return {"state": deploy["state"]}


def fix_from_tests(project_id):
    """テストかデプロイが失敗したとき、白石さんにログを読んで直してもらう（直したら、もう一度レビューして完成に戻る）"""
    from dept_work import kick, start_implementation
    item = dp.get(project_id)
    deploy = dict((item or {}).get("deploy") or {})
    if not item or deploy.get("state") not in ("tests_failed", "failed"):
        raise ValueError("テストかデプロイが失敗した案件だけ、この操作ができます。")
    rw = dict(item.get("rework") or {})
    if deploy["state"] == "failed":
        # デプロイの失敗は、ほとんどが設計図（template.yaml）の誤り
        paths = [p for p in ("template.yaml",) if p in (item.get("artifacts") or {})]
        feedback = ("AWS へのデプロイ（sam deploy）が、次のように失敗しました。template.yaml の誤りを直してください。"
                    "プロパティの名前・値の形・必須の項目を、AWS の CloudFormation / SAM の仕様どおりにすること。\n"
                    + deploy.get("log", ""))
    else:
        paths = files_in_log(item, deploy.get("log", ""))
        feedback = ("CodeBuild でテストを動かしたら、次のように失敗しました。テストかコードの誤りを直してください。"
                    "コードが正しくテストが間違っているなら、テストのほうを直してください。\n" + deploy.get("log", ""))
    was = deploy["state"]
    rw["実装"] = int(rw.get("実装", 0)) + 1
    deploy["state"] = ""
    dp.update_fields(project_id, {"status": "進行中", "rework": rw, "deploy": deploy, "finish_step": "report"})
    dp.append_history(project_id, "", "部長", "テストが通るように直してください。" if was == "tests_failed"
                      else "デプロイが通るように、template.yaml を直してください。")
    start_implementation(project_id, paths, "fix", feedback[-4000:])
    kick(project_id)


def files_in_log(item, log):
    """エラーのログに名前が出てくるファイルだけを選ぶ（関係ないファイルまで直して料金がかさまないように）"""
    candidates = [p for p in sorted(item.get("artifacts") or {})
                  if not p.startswith(("drafts/", "docs/")) and p != "README.md"]
    found = [p for p in candidates if p in log]
    for p in candidates:  # 「app.py」のように、ファイル名だけで出てくることもある
        name = p.rsplit("/", 1)[-1]
        if p not in found and re.search(r"(?<![\w./-])" + re.escape(name) + r"\b", log):
            found.append(p)
    if not found:
        found = [p for p in ("tests/test_app.py", "backend/app.py") if p in candidates]
    # テストが落ちたときは、本体のほうに誤りがあることもある（直す所がなければ「OK」と返すので、料金は小さい）
    if any(p.startswith("tests/") for p in found) and "backend/app.py" in candidates and "backend/app.py" not in found:
        found.append("backend/app.py")
    return found


def public(item):
    d = dict(item.get("deploy") or {})
    return {
        "state": d.get("state", ""), "state_label": DEPLOY_STATES.get(d.get("state", ""), d.get("state", "")),
        "app_url": d.get("app_url", ""), "repo_url": d.get("repo_url", ""), "log": d.get("log", ""),
        "finished_at": d.get("finished_at", ""),
    }
