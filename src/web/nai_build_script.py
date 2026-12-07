"""NAI v13 D5: AIデジタル部のビルド係（CodeBuild の中で動く。NAI の Lambda では動かさない）

zip の中身:  _nai_build.py（このファイル）と app/（部が作ったアプリ）
環境変数:
  MODE            deploy（テスト → GitHub → デプロイ）/ delete（片付け）
  PROJECT_ID      案件の ID
  STACK_NAME      部のアカウントに作るスタックの名前
  TARGET_ROLE_ARN 部のアカウントで借りる役割（nai-dept-deploy）
  REPO_NAME       GitHub の非公開リポジトリの名前
  TOKEN_PARAM     GitHub のトークンを入れた Parameter Store の名前
  RESULT_BUCKET / RESULT_KEY  結果（result.json）を置く場所（NAI のアカウント）
  SKIP_TESTS      1 ならテストを飛ばす
結果は必ず result.json に書いて S3 に置く（NAI の作業係がそれを読んで、案件に記録する）
"""
import ast
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request

import boto3

REGION = os.environ.get("AWS_REGION", "ap-northeast-1")
APP = os.path.join(os.getcwd(), "app")
result = {"mode": os.environ.get("MODE", "deploy"), "tests": "skipped", "github": "", "deploy": "", "outputs": {},
          "log": "", "error": ""}
SECRETS = []  # ログに出さない文字（GitHub のトークン）


def mask(text):
    for x in SECRETS:
        text = text.replace(x, "***")
    return text


def sh(cmd, cwd=APP, env=None):
    """コマンドを動かして (成功したか, 出力の最後の部分) を返す"""
    p = subprocess.run(cmd, cwd=cwd, env=env, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    out = mask(p.stdout)
    print(mask(cmd))
    print(out)
    return p.returncode == 0, out[-3000:]


def target_env():
    """部のアカウントの役割を借りた環境変数"""
    creds = boto3.client("sts").assume_role(RoleArn=os.environ["TARGET_ROLE_ARN"],
                                            RoleSessionName="nai-dept-build")["Credentials"]
    env = dict(os.environ)
    env.update({"AWS_ACCESS_KEY_ID": creds["AccessKeyId"], "AWS_SECRET_ACCESS_KEY": creds["SecretAccessKey"],
                "AWS_SESSION_TOKEN": creds["SessionToken"], "AWS_DEFAULT_REGION": REGION})
    env.pop("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", None)  # CodeBuild 自身の権限を使わないように
    return env, creds


# import の名前と、pip で入れるときの名前が違うもの
PIP_NAMES = {"jwt": "PyJWT", "yaml": "PyYAML", "PIL": "Pillow", "dateutil": "python-dateutil",
             "dotenv": "python-dotenv", "bs4": "beautifulsoup4", "Crypto": "pycryptodome"}
LAMBDA_HAS = {"boto3", "botocore", "s3transfer", "jmespath", "urllib3", "dateutil", "six"}  # Lambda に最初から入っている


def ensure_requirements():
    """backend/requirements.txt がなければ、コードの import から作る（部員が書き忘れたとき用）"""
    backend = os.path.join(APP, "backend")
    req = os.path.join(backend, "requirements.txt")
    if os.path.exists(req) or not os.path.isdir(backend):
        return []
    local = {f[:-3] for f in os.listdir(backend) if f.endswith(".py")} | {
        d for d in os.listdir(backend) if os.path.isdir(os.path.join(backend, d))}
    found = set()
    for root, _, names in os.walk(backend):
        for name in names:
            if not name.endswith(".py"):
                continue
            try:
                tree = ast.parse(open(os.path.join(root, name), encoding="utf-8").read())
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    found.update(a.name.split(".")[0] for a in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                    found.add(node.module.split(".")[0])
    needed = sorted(PIP_NAMES.get(m, m) for m in found
                    if m not in sys.stdlib_module_names and m not in local and m not in LAMBDA_HAS and m != "backend")
    if needed:
        with open(req, "w", encoding="utf-8") as f:
            f.write("\n".join(needed) + "\n")
        print("backend/requirements.txt を作りました:", needed)
    return needed


def run_tests():
    if os.environ.get("SKIP_TESTS") == "1" or not os.path.isdir(os.path.join(APP, "tests")):
        result["tests"] = "skipped"
        return True
    if os.path.exists(os.path.join(APP, "backend", "requirements.txt")):
        sh("pip install -q -r backend/requirements.txt")
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([os.path.join(APP, "backend"), APP]),
               AWS_DEFAULT_REGION=REGION)
    ok, out = sh("python -m pytest -q tests", env=env)
    result["tests"] = "passed" if ok else "failed"
    result["log"] = out
    return ok


def github_request(method, url, token, body=None):
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body else None,
                                 headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                                          "User-Agent": "nai-dept-build"})
    try:
        with urllib.request.urlopen(req, timeout=20) as res:
            return res.status, json.loads(res.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def push_github():
    try:
        token = boto3.client("ssm", region_name=REGION).get_parameter(
            Name=os.environ["TOKEN_PARAM"], WithDecryption=True)["Parameter"]["Value"].strip()
    except Exception:
        result["github"] = "skipped: token not registered"
        return
    SECRETS.append(token)
    status, me = github_request("GET", "https://api.github.com/user", token)
    if status != 200:
        result["github"] = f"error: token check failed ({status})"
        return
    login, repo = me["login"], os.environ["REPO_NAME"]
    status, body = github_request("POST", "https://api.github.com/user/repos", token,
                                  {"name": repo, "private": True, "description": "Built by NAI AI Digital Dept"})
    if status not in (201, 422):  # 422 = もうある
        result["github"] = f"error: create repo failed ({status}) {body.get('message', '')}"
        return
    remote = f"https://x-access-token:{token}@github.com/{login}/{repo}.git"
    cmds = ["git init -q -b main", "git config user.name 'NAI AI Digital Dept'",
            "git config user.email 'nai-dept@users.noreply.github.com'", "git add -A",
            "git commit -q -m 'Update from NAI AI Digital Dept' || true",
            f"git push -q --force '{remote}' main"]
    for c in cmds:
        ok, out = sh(c)
        if not ok:
            result["github"] = "error: " + out[-300:]
            return
    result["github"] = f"https://github.com/{login}/{repo}"


def deploy():
    env, _ = target_env()
    stack = os.environ["STACK_NAME"]
    ok, out = sh("sam build", env=env)
    if not ok:
        result["deploy"], result["log"] = "failed", out
        return
    ok, out = sh(f"sam deploy --stack-name {stack} --resolve-s3 --capabilities CAPABILITY_IAM CAPABILITY_NAMED_IAM "
                 f"--no-confirm-changeset --no-fail-on-empty-changeset --region {REGION}", env=env)
    cfn = boto3.client("cloudformation", region_name=REGION, aws_access_key_id=env["AWS_ACCESS_KEY_ID"],
                       aws_secret_access_key=env["AWS_SECRET_ACCESS_KEY"], aws_session_token=env["AWS_SESSION_TOKEN"])
    if not ok:
        result["deploy"], result["log"] = "failed", out + failure_details(cfn, stack)
        cleanup_failed_stack(cfn, stack)
        return
    outs = cfn.describe_stacks(StackName=stack)["Stacks"][0].get("Outputs", [])
    result["outputs"] = {o["OutputKey"]: o["OutputValue"] for o in outs}
    result["deploy"] = "ok"


def failure_details(cfn, stack):
    """失敗の詳しい理由（事前点検の結果と、失敗したリソース）を取り出す"""
    lines = []
    try:  # 事前点検（Early Validation）の結果は、スタックではなく変更セットに記録される
        sets = sorted(cfn.list_change_sets(StackName=stack).get("Summaries", []),
                      key=lambda x: str(x.get("CreationTime", "")), reverse=True)
        events = []
        if sets:
            res = cfn.describe_events(ChangeSetName=sets[0]["ChangeSetId"])
            events = res.get("OperationEvents", []) or res.get("Events", [])
            if sets[0].get("StatusReason"):
                lines.append("変更セット：" + sets[0]["StatusReason"])
        for e in events:
            text = json.dumps(e, ensure_ascii=False, default=str)
            if "FAIL" in text.upper():
                keep = {k: v for k, v in e.items() if any(w in k for w in (
                    "Logical", "Validation", "Reason", "Status", "Type", "Path"))}
                lines.append(json.dumps(keep, ensure_ascii=False, default=str))
    except Exception as ex:
        lines.append(f"(describe_events: {type(ex).__name__})")
    try:  # 作っている途中で失敗したリソース
        for e in cfn.describe_stack_events(StackName=stack)["StackEvents"][:30]:
            if "FAILED" in e.get("ResourceStatus", ""):
                lines.append(f"{e.get('LogicalResourceId')} {e.get('ResourceType')} {e.get('ResourceStatus')}: "
                             f"{e.get('ResourceStatusReason', '')}")
    except Exception:
        pass
    return ("\n\n=== 失敗の詳しい理由 ===\n" + "\n".join(lines[:20])) if lines else ""


def cleanup_failed_stack(cfn, stack):
    """一度も作れなかったスタック（REVIEW_IN_PROGRESS / ROLLBACK_COMPLETE）は消しておく（次のデプロイの邪魔になるため）"""
    try:
        status = cfn.describe_stacks(StackName=stack)["Stacks"][0]["StackStatus"]
        if status in ("REVIEW_IN_PROGRESS", "ROLLBACK_COMPLETE"):
            cfn.delete_stack(StackName=stack)
            cfn.get_waiter("stack_delete_complete").wait(StackName=stack, WaiterConfig={"Delay": 5, "MaxAttempts": 60})
    except Exception:
        pass


def delete():
    env, creds = target_env()
    cfn = boto3.client("cloudformation", region_name=REGION, aws_access_key_id=creds["AccessKeyId"],
                       aws_secret_access_key=creds["SecretAccessKey"], aws_session_token=creds["SessionToken"])
    stack = os.environ["STACK_NAME"]
    cfn.delete_stack(StackName=stack)
    cfn.get_waiter("stack_delete_complete").wait(StackName=stack, WaiterConfig={"Delay": 10, "MaxAttempts": 90})
    result["deploy"] = "deleted"


def main():
    try:
        added = [] if result["mode"] == "delete" else ensure_requirements()
        if added:
            result["requirements_added"] = added
        if result["mode"] == "delete":
            delete()
        elif run_tests():
            push_github()
            deploy()
    except Exception as e:
        result["error"] = f"{type(e).__name__}: {str(e)[:500]}"
    print(json.dumps(result, ensure_ascii=False, indent=2))
    boto3.client("s3", region_name=REGION).put_object(
        Bucket=os.environ["RESULT_BUCKET"], Key=os.environ["RESULT_KEY"],
        Body=json.dumps(result, ensure_ascii=False).encode("utf-8"))


if __name__ == "__main__":
    main()
    sys.exit(0)
