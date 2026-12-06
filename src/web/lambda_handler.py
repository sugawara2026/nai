"""AWS Lambda で NAI（Flask）を動かすための入口

API Gateway から届いたリクエストを Flask に渡し、Flask の返事を API Gateway に返す。
"""
import os

os.environ.setdefault("NAI_AUTH_ENABLED", "1")

from apig_wsgi import make_lambda_handler  # noqa: E402

from app import app  # noqa: E402

lambda_handler = make_lambda_handler(app)
