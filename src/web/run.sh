#!/bin/bash
# Start NAI (Flask) with gunicorn. Lambda Web Adapter forwards requests to port 8080.
export PYTHONPATH="$LAMBDA_TASK_ROOT:$PYTHONPATH"
export NAI_AUTH_ENABLED=1
exec python3 -m gunicorn --bind 127.0.0.1:8080 --workers 1 --worker-class gthread --threads 8 --timeout 0 app:app
