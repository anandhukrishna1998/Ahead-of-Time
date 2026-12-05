#!/usr/bin/env bash
set -euo pipefail
release=$(pwd)
bucket=$1
region=$2
base=/opt/sentinel-timestral
dnf -y install python3.11 python3.11-pip openssl
if ! id sentinel-model >/dev/null 2>&1; then
    useradd --system --no-create-home --shell /sbin/nologin sentinel-model
fi
install -d "$base" "$base/tls" "$base/models"
python3.11 -m venv "$base/venv"
py="$base/venv/bin/python"
export PIP_DISABLE_PIP_VERSION_CHECK=1
"$py" -m pip install --no-cache-dir 'https://download-r2.pytorch.org/whl/cpu/torch-2.14.1%2Bcpu-cp311-cp311-manylinux_2_28_x86_64.whl#sha256=5e38154c8896d426a5df58bf2276b603e82184dfae4f54d77dbb212f36e34f37'
readarray -t pins < <("$py" -c 'from sentinel.timestral_contract import *; print(RUNTIME, CHECKPOINT, WEIGHTS_SHA256, sep="\n")')
runtime=${pins[0]}
revision=${pins[1]}
weights_hash=${pins[2]}
"$py" -m pip install --no-cache-dir numpy==2.2.6 safetensors==0.8.0 huggingface-hub==2.2.0 \
    "https://codeload.github.com/mistralai/timestral/zip/$runtime" fastapi==0.165.1 uvicorn==0.55.0
model="$base/models/$revision"
install -d "$model"
if ! echo "$weights_hash  $model/model.safetensors" | sha256sum --check --status; then
    curl --retry 3 -fsSL "https://huggingface.co/mistralai/Timestral-28M/resolve/$revision/model.safetensors?download=true" -o "$model/weights.part"
    echo "$weights_hash  $model/weights.part" | sha256sum --check --status
    mv "$model/weights.part" "$model/model.safetensors"
fi
for file in config.json LICENSE; do
    curl --retry 3 -fsSL "https://huggingface.co/mistralai/Timestral-28M/resolve/$revision/$file" -o "$model/$file.part"
    mv "$model/$file.part" "$model/$file"
done
token=$(curl -fsS -X PUT -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' http://169.254.169.254/latest/api/token)
ip=$(curl -fsS -H "X-aws-ec2-metadata-token: $token" http://169.254.169.254/latest/meta-data/local-ipv4)
tls="$base/tls"
if ! { test -s "$tls/ca.pem" && openssl x509 -in "$tls/server.pem" -noout -checkip "$ip" -checkend 604800 | grep -q 'does match'; }; then
    scratch=$(mktemp -d)
    openssl req -x509 -newkey rsa:2048 -nodes -days 730 -subj '/CN=Sentinel Timestral Private CA' \
        -addext 'basicConstraints=critical,CA:TRUE' -addext 'keyUsage=critical,keyCertSign,cRLSign' \
        -keyout "$scratch/ca.key" -out "$scratch/ca.pem" 2>/dev/null
    openssl req -new -newkey rsa:2048 -nodes -subj '/CN=sentinel-timestral' \
        -keyout "$scratch/server.key" -out "$scratch/server.csr" 2>/dev/null
    printf 'subjectAltName=IP:%s\nbasicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\nauthorityKeyIdentifier=keyid,issuer\n' "$ip" > "$scratch/leaf.ext"
    openssl x509 -req -in "$scratch/server.csr" -CA "$scratch/ca.pem" -CAkey "$scratch/ca.key" \
        -CAcreateserial -days 365 -extfile "$scratch/leaf.ext" -out "$scratch/server.pem"
    install -m 0644 "$scratch/ca.pem" "$scratch/server.pem" "$tls"
    install -m 0640 -o root -g sentinel-model "$scratch/server.key" "$tls/server.key"
    rm -f "$scratch/ca.key" "$scratch/server.key" "$scratch/server.csr" "$scratch/server.pem" "$scratch/ca.pem" "$scratch/ca.srl" "$scratch/leaf.ext"
    rmdir "$scratch"
fi
cat >/etc/systemd/system/sentinel-timestral.service <<UNIT
[Unit]
Description=Sentinel Timestral CPU inference
After=network-online.target
[Service]
User=sentinel-model
Group=sentinel-model
WorkingDirectory=$release
Environment=TIMESTRAL_MODEL_DIR=$model
Environment=HF_HUB_OFFLINE=1
Environment=HF_HUB_DISABLE_TELEMETRY=1
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=$py -m uvicorn sentinel.timestral_server:app --host $ip --port 443 --workers 1 --no-access-log --ssl-keyfile $tls/server.key --ssl-certfile $tls/server.pem
Restart=on-failure
RestartSec=3
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
AmbientCapabilities=CAP_NET_BIND_SERVICE
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable sentinel-timestral.service
systemctl restart sentinel-timestral.service
curl --silent --show-error --fail --retry 30 --retry-connrefused --retry-delay 2 \
    --cacert "$tls/ca.pem" "https://$ip/health" -o "$base/health.json"
"$py" - "$ip" "$tls/ca.pem" "$base/endpoint.json" <<'PY'
import json, sys
from pathlib import Path
Path(sys.argv[3]).write_text(json.dumps({"url": "https://" + sys.argv[1], "ca_pem": Path(sys.argv[2]).read_text()}))
PY
aws s3 cp "$base/endpoint.json" "s3://$bucket/timestral/endpoint.json" --region "$region" --only-show-errors
cat "$base/health.json"
