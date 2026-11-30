#!/usr/bin/env bash
# One-command install of the Verification Copilot demo on an Ubuntu server (e.g. an Oracle free VM).
#   curl -fsSL https://raw.githubusercontent.com/MontaserAlajamy/verification-copilot/main/deploy/vps/install.sh | sudo bash
# Re-run it to update. It asks once for an OpenRouter key (leave empty for the offline fake model).
set -euo pipefail
APP=/opt/verification-copilot
DATA=/var/lib/copilot
ENVF=/etc/verification-copilot.env
PORT=8081
MODEL=nvidia/nemotron-3.5-super-vl
VISION=qwen/qwen3.7-flash

echo "== packages"
apt-get update -qq && apt-get install -y -qq git curl ca-certificates iptables >/dev/null
id -u copilot >/dev/null 2>&1 || useradd --system --home-dir "$DATA" --create-home --shell /usr/sbin/nologin copilot
mkdir -p "$DATA" && chown copilot "$DATA"

echo "== code"
if [ -d "$APP/.git" ]; then git -c safe.directory="$APP" -C "$APP" pull -q --ff-only; else git clone -q https://github.com/MontaserAlajamy/verification-copilot "$APP"; fi
command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin INSTALLER_NO_MODIFY_PATH=1 sh >/dev/null
cd "$APP" && UV_PYTHON_INSTALL_DIR=/opt/uv-python uv sync --frozen --no-dev -q
mkdir -p "$DATA/storage" && chown -R copilot "$DATA"
chown -R copilot "$APP"

echo "== settings ($ENVF)"
if [ ! -f "$ENVF" ]; then
  KEY=""
  if [ -r /dev/tty ]; then
    printf "OpenRouter API key for the demo (input hidden; Enter = reuse the Helpdesk key or the offline fake model): " > /dev/tty
    read -rs KEY < /dev/tty || true; echo > /dev/tty
  fi
  # reuse the OpenRouter key of the Helpdesk demo on the same server, if there is one
  if [ -z "$KEY" ] && [ -f /etc/helpdesk-agent.env ]; then
    KEY=$(sed -n 's/^OPENAI_API_KEY=//p' /etc/helpdesk-agent.env | head -1)
    [ -n "$KEY" ] && echo "Reusing the OpenRouter key from /etc/helpdesk-agent.env"
  fi
  umask 077
  BASE="DEMO_MODE=1\nDATABASE_URL=sqlite+aiosqlite:///$DATA/copilot.db\nSTORAGE_DIR=$DATA/storage\nSEED_ON_START=1\n"
  if [ -n "$KEY" ]; then
    printf "${BASE}LLM_PROVIDER=openai\nOPENAI_BASE_URL=https://openrouter.ai/api/v1\nLLM_MODEL=%s\nVISION_MODEL=%s\nOPENAI_API_KEY=%s\nPRICE_IN=0.15\nPRICE_OUT=0.47\n" "$MODEL" "$VISION" "$KEY" > "$ENVF"
  else
    printf "${BASE}LLM_PROVIDER=fake\n" > "$ENVF"
  fi
  chmod 600 "$ENVF"
fi

echo "== service"
cat > /etc/systemd/system/verification-copilot.service <<UNIT
[Unit]
Description=Verification Copilot demo
After=network-online.target
[Service]
User=copilot
WorkingDirectory=$APP
EnvironmentFile=$ENVF
ExecStart=$APP/.venv/bin/uvicorn --factory eduverify.api:app_factory --host 0.0.0.0 --port $PORT --proxy-headers --forwarded-allow-ips=*
Restart=always
RestartSec=3
MemoryMax=600M
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable -q verification-copilot
systemctl restart verification-copilot

echo "== firewall (port $PORT)"
iptables -C INPUT -p tcp --dport $PORT -j ACCEPT 2>/dev/null || iptables -I INPUT 5 -p tcp --dport $PORT -j ACCEPT
command -v netfilter-persistent >/dev/null && netfilter-persistent save >/dev/null 2>&1 || true

echo "== waiting for the app to start (up to 90 s)"
for i in $(seq 1 45); do curl -fsS "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1 && break; sleep 2; done
if curl -fsS "http://127.0.0.1:$PORT/healthz" >/dev/null; then
  echo "OK: running on port $PORT. Model: $(curl -fsS http://127.0.0.1:$PORT/v1/meta | sed 's/.*"model":"\([^"]*\)".*/\1/')"
  echo "Change the model or key: sudo nano $ENVF && sudo systemctl restart verification-copilot"
else
  echo "Not answering. Last log lines:"; journalctl -u verification-copilot -n 25 --no-pager || true
fi
