"""NAI v13 D5: AIデジタル部のビルド係（CodeBuild の中で動く。NAI の Lambda では動かさない）

zip の中身:  _nai_build.py（このファイル）と app/（部が作ったアプリ）
環境変数:
  MODE            deploy（テスト → GitHub → デプロイ）/ delete（片付け）/ check（作っている途中のテストと点検だけ）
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
import re
import subprocess
import sys
import urllib.error
import urllib.request

import boto3

REGION = os.environ.get("AWS_REGION", "ap-northeast-1")
APP = os.path.join(os.getcwd(), "app")
result = {"mode": os.environ.get("MODE", "deploy"), "tests": "skipped", "github": "", "deploy": "", "outputs": {},
          "log": "", "error": ""}
TEST_FILE = "tests/test_app.py"
SECRETS = []  # ログに出さない文字（GitHub のトークン）


def mask(text):
    for x in SECRETS:
        text = text.replace(x, "***")
    return text


def sh(cmd, cwd=None, env=None, limit=3000):
    """コマンドを動かして (成功したか, 出力の最後の部分) を返す"""
    p = subprocess.run(cmd, cwd=cwd or APP, env=env, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    out = mask(p.stdout)
    print(mask(cmd))
    print(out)
    return p.returncode == 0, out[-limit:]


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


def test_env():
    """テストを動かす環境変数。AI が書いたコードなので、CodeBuild の本物の権限は渡さない"""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AWS_", "CODEBUILD_"))}
    env.update({"PYTHONPATH": os.pathsep.join([os.path.join(APP, "backend"), APP]), "AWS_DEFAULT_REGION": REGION,
                "AWS_REGION": REGION, "AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
                "AWS_EC2_METADATA_DISABLED": "true"})
    return env


def run_tests():
    if os.environ.get("SKIP_TESTS") == "1" or not os.path.isdir(os.path.join(APP, "tests")):
        result["tests"] = "skipped"
        return True
    if os.path.exists(os.path.join(APP, "backend", "requirements.txt")):
        ok, out = sh("pip install -q -r backend/requirements.txt")
        if not ok:
            result["tests"], result["log"] = "failed", "点検：backend/requirements.txt の部品を入れられません\n" + out
            return False
    ok, out = sh("timeout 240 python -m pytest -q --tb=short -p no:cacheprovider tests", env=test_env(), limit=7000)
    if not ok and not re.search(r"\b(failed|errors?)\b", out):
        out += "\n点検：テストが最後まで終わりませんでした（4分で打ち切り。終わらない処理がないか確かめてください）"
    result["tests"] = "passed" if ok else "failed"
    result["log"] = out
    return ok


# 画面を本物の URL と同じ形で呼び出し、index.html が使うファイルまで届くかを確かめる（別のプロセスで動かす）
PAGE_CHECK = r"""
import base64, html.parser, json, posixpath, sys
from urllib.parse import urljoin, urlparse
from unittest import mock
import boto3
boto3.resource = mock.MagicMock(); boto3.client = mock.MagicMock()
import app
def get(path):
    r = app.lambda_handler({"version": "2.0", "rawPath": path, "rawQueryString": "", "headers": {}, "isBase64Encoded": False,
        "requestContext": {"http": {"method": "GET", "path": path}}}, None)
    body = r.get("body") or ""
    if r.get("isBase64Encoded"): body = base64.b64decode(body).decode("utf-8", "replace")
    return int(r.get("statusCode", 200)), body
class P(html.parser.HTMLParser):
    refs, viewport = [], False
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "script" and a.get("src"): self.refs.append(a["src"])
        if tag == "link" and a.get("href") and "stylesheet" in (a.get("rel") or ""): self.refs.append(a["href"])
        if tag == "meta" and (a.get("name") or "").lower() == "viewport": self.viewport = True
status, page = get("/")
if status != 200 or "<" not in page: print(f"点検：GET / が画面を返しません（{status}）"); sys.exit()
p = P(); p.feed(page)
if not p.viewport: print("点検：index.html に viewport の meta がありません（スマホで小さく表示される）")
for ref in p.refs:
    u = urlparse(urljoin("https://app.local/", ref))
    if u.netloc != "app.local": continue
    status, body = get(u.path)
    if status != 200 or not body.strip(): print(f"点検：index.html が使う {ref} を backend/app.py が返しません（{status}）")
"""


def extra_checks():
    """テストではわからない所の点検：画面のファイル・JavaScript の文法・template.yaml。見つけた問題を返す"""
    problems = []
    if not os.path.isfile(os.path.join(APP, TEST_FILE)):
        problems.append(f"点検：{TEST_FILE} がありません。pytest のテストを書いてください")
    template = os.path.join(APP, "template.yaml")
    env = test_env()
    if os.path.exists(template):  # Lambda に渡す環境変数（表の名前など）を、仮の値で入れておく
        for name in re.findall(r"^\s+([A-Z][A-Z0-9_]+):", open(template, encoding="utf-8").read(), re.M):
            env.setdefault(name, "test")
    try:
        p = subprocess.run([sys.executable, "-c", PAGE_CHECK], cwd=APP, env=env, text=True, timeout=60,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        problems += [x for x in p.stdout.splitlines() if x.startswith("点検：")]
        if p.returncode != 0:
            problems.append("点検：backend/app.py で画面（GET /）を呼び出すとエラーになります\n" + p.stderr[-1500:])
    except subprocess.TimeoutExpired:
        problems.append("点検：backend/app.py で画面（GET /）を呼び出しても、60秒たっても終わりません")
    if subprocess.run("command -v node", shell=True, stdout=subprocess.DEVNULL).returncode == 0:
        for root, _, names in os.walk(os.path.join(APP, "backend")):
            for name in names:
                path = os.path.join(root, name)
                # import / export を使う JS は、この方法では正しく調べられないので飛ばす
                if name.endswith(".js") and not re.search(r"^\s*(import|export)\s", open(path, encoding="utf-8").read(), re.M):
                    q = subprocess.run(["node", "--check", path], text=True, capture_output=True)
                    if q.returncode != 0:
                        problems.append(f"点検：{os.path.relpath(path, APP)} の文法が誤っています\n{q.stderr[-800:]}")
    if not os.path.exists(template):
        problems.append("点検：template.yaml がありません")
    else:
        try:  # 警告は無視して、確実な誤り（E）だけを見る
            q = subprocess.run(["cfn-lint", "-t", template, "--regions", REGION, "--ignore-checks", "W", "I"],
                               text=True, capture_output=True, timeout=120)
            if q.returncode != 0 and re.search(r"^E\d{4}", q.stdout, re.M):
                problems.append("点検：template.yaml に誤りがあります\n" + q.stdout[-2000:].replace(APP + os.sep, ""))
        except (OSError, subprocess.TimeoutExpired):
            pass  # 点検の道具がないときは飛ばす（デプロイのときに確かめる）
    return problems


def check():
    ok = run_tests()
    result["tests"] = ""  # 点検の途中で止まったときに、合格にならないように
    problems = extra_checks()
    result["tests"] = "passed" if ok and not problems else "failed"
    result["log"] = "\n".join([result["log"]] + problems).strip()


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
        elif result["mode"] == "check":
            check()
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
