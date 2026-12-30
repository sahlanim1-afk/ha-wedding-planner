#!/bin/sh
set -e
mkdir -p /data
rm -f /data/public_url.txt

ENABLE_TUNNEL=$(python3 -c "import json,pathlib; p=pathlib.Path('/data/options.json'); d=json.loads(p.read_text()) if p.exists() else {}; print('true' if d.get('enable_remote_tunnel', False) else 'false')")
CF_TOKEN=$(python3 -c "import json,pathlib; p=pathlib.Path('/data/options.json'); d=json.loads(p.read_text()) if p.exists() else {}; print(d.get('cloudflare_tunnel_token') or '')")

if [ -n "$CF_TOKEN" ]; then
  echo "Starting named Cloudflare Tunnel..."
  cloudflared tunnel --no-autoupdate run --token "$CF_TOKEN" &
elif [ "$ENABLE_TUNNEL" = "true" ]; then
  echo "Starting Cloudflare Quick Tunnel for Wedding Guest List..."
  (
    cloudflared tunnel --no-autoupdate --url http://127.0.0.1:8131 2>&1 | while IFS= read -r line; do
      echo "$line"
      url=$(echo "$line" | grep -oE 'https://[a-zA-Z0-9-]+\.trycloudflare\.com' | head -n 1)
      if [ -n "$url" ]; then
        echo "$url" > /data/public_url.txt
        echo "PUBLIC_WEDDING_URL=$url"
      fi
    done
  ) &
fi

exec uvicorn app:app --host 0.0.0.0 --port 8131 --proxy-headers --forwarded-allow-ips="*"
