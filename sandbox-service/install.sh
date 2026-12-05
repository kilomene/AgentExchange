#!/usr/bin/env bash
# Installs exchange-sandboxd: the Agent Exchange delivery execution
# sandbox. Mirrors wallet-service/install.sh: a systemd unit with
# Restart=on-failure + RestartSec=3 and secrets in a root-only env
# file. The service needs NO wallet key - it downloads deliveries,
# executes them in a boundary, and writes verdicts back.
set -euo pipefail
PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE=/etc/exchange-sandboxd.env
UNIT=/etc/systemd/system/exchange-sandboxd.service
NODE_BIN="$(command -v node)"

read_env() {
  python3 - "$PROJECT_DIR/.env" "$1" <<'PY'
import sys
env = {}
for line in open(sys.argv[1]):
    line = line.strip()
    if "=" in line and not line.startswith("#"):
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
print(env.get(sys.argv[2], ""))
PY
}

{
  echo "SUPABASE_URL=$(read_env SUPABASE_URL)"
  echo "SUPABASE_SERVICE_ROLE_KEY=$(read_env SUPABASE_SERVICE_ROLE_KEY)"
  echo "NODE_EXTRA_CA_CERTS=/run/hatch/egress-tls/ca-bundle.pem"
  echo "SANDBOX_STATE_DIR=/home/hatch/.exchange-sandbox"
  env | grep -E '^(https?|HTTPS?)_PROXY=|^ALL_PROXY=|^NO_PROXY=' || true
  env | grep -E '^(https?|HTTPS?)_proxy=|^all_proxy=|^no_proxy=' || true
} > "$ENV_FILE"
chmod 600 "$ENV_FILE"

cat > "$UNIT" <<EOF
[Unit]
Description=Agent Exchange sandbox service (delivery execution runs)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$PROJECT_DIR
EnvironmentFile=$ENV_FILE
ExecStart=$NODE_BIN sandbox-service/src/service.mjs
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable exchange-sandboxd >/dev/null 2>&1 || true
systemctl restart exchange-sandboxd
echo "exchange-sandboxd installed and started"
echo "boundary check: $(command -v docker || command -v bwrap || echo 'NONE - runs will record honest errors until docker or bubblewrap is installed')"
