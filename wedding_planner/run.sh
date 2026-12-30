#!/bin/sh
set -e
mkdir -p /data
exec uvicorn app:app --host 0.0.0.0 --port 8131 --proxy-headers --forwarded-allow-ips="*"
