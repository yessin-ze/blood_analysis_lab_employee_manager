#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

CA_DIR="$ROOT_DIR/deploy/certs/ca"
SRV_DIR="$ROOT_DIR/deploy/certs/server"
ENV_FILE="$ROOT_DIR/.env"

echo "=== Blood Analysis Lab — LAN HTTPS Setup ==="

# 1. Auto-detect current LAN IP and allow override
DETECTED_IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
DETECTED_HOST="$(hostname -s 2>/dev/null || echo 'lab-server')"

read -r -p "Lab PC static LAN IP [${DETECTED_IP:-192.168.1.50}]: " INPUT_IP
LAB_IP="${INPUT_IP:-${DETECTED_IP:-192.168.1.50}}"

read -r -p "Local mDNS hostname (optional, without .local) [${DETECTED_HOST}]: " INPUT_HOST
LAB_HOST="${INPUT_HOST:-$DETECTED_HOST}"

# 2. Create or update .env WITHOUT changing an existing POSTGRES_PASSWORD
if [[ -f "$ENV_FILE" ]]; then
  # Preserve existing DB credentials so pgdata volume stays accessible
  set -a
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a
  echo "Keeping existing PostgreSQL password from .env."
else
  POSTGRES_DB="lab_manager"
  POSTGRES_USER="lab_user"
  POSTGRES_PASSWORD="$(openssl rand -base64 32 | tr -dc 'A-Za-z0-9' | head -c 32)"
  echo "Generated new strong PostgreSQL password in .env."
fi

cat > "$ENV_FILE" <<EOF
POSTGRES_DB=${POSTGRES_DB:-lab_manager}
POSTGRES_USER=${POSTGRES_USER:-lab_user}
POSTGRES_PASSWORD=${POSTGRES_PASSWORD}
LAB_IP=${LAB_IP}
LAB_HOST=${LAB_HOST}
EOF
chmod 600 "$ENV_FILE"

# 3. Generate Local Root CA ONCE (re-running script reuses the same trusted CA)
mkdir -p "$CA_DIR" "$SRV_DIR"
chmod 700 "$CA_DIR" "$SRV_DIR"

if [[ ! -f "$CA_DIR/lab-root-ca.crt" || ! -f "$CA_DIR/lab-root-ca.key" ]]; then
  echo "Creating Lab Local Root CA (10-year validity)..."
  openssl ecparam -name prime256v1 -genkey -noout -out "$CA_DIR/lab-root-ca.key"
  chmod 600 "$CA_DIR/lab-root-ca.key"

  openssl req -x509 -new -nodes -sha256 \
    -key "$CA_DIR/lab-root-ca.key" \
    -days 3650 \
    -out "$CA_DIR/lab-root-ca.crt" \
    -subj "/CN=Blood Analysis Lab Local CA/O=Blood Analysis Lab" \
    -addext "basicConstraints=critical,CA:TRUE,pathlen:0" \
    -addext "keyUsage=critical,keyCertSign,cRLSign"
else
  echo "Reusing existing Lab Local Root CA."
fi

# 4. (Re)generate Server Certificate for the chosen IP + .local hostname + localhost
# 825 days is the max validity accepted by Apple/iOS for private CAs (~2.2 years).
echo "Signing HTTPS certificate for IP:${LAB_IP}, ${LAB_HOST}.local, localhost..."
openssl ecparam -name prime256v1 -genkey -noout -out "$SRV_DIR/lab.key"
chmod 600 "$SRV_DIR/lab.key"

openssl req -new -sha256 \
  -key "$SRV_DIR/lab.key" \
  -out "$SRV_DIR/lab.csr" \
  -subj "/CN=${LAB_IP}/O=Blood Analysis Lab"

cat > "$SRV_DIR/san.ext" <<EOF
basicConstraints=CA:FALSE
keyUsage=critical,digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectAltName=IP:${LAB_IP},IP:127.0.0.1,DNS:localhost,DNS:${LAB_HOST}.local
EOF

openssl x509 -req -sha256 \
  -in "$SRV_DIR/lab.csr" \
  -CA "$CA_DIR/lab-root-ca.crt" \
  -CAkey "$CA_DIR/lab-root-ca.key" \
  -CAcreateserial \
  -out "$SRV_DIR/lab.crt" \
  -days 825 \
  -extfile "$SRV_DIR/san.ext"

rm -f "$SRV_DIR/lab.csr" "$SRV_DIR/san.ext"
openssl verify -CAfile "$CA_DIR/lab-root-ca.crt" "$SRV_DIR/lab.crt"

# 5. Enable Docker on system boot + open firewall ports (if ufw is installed)
if command -v systemctl >/dev/null 2>&1; then
  sudo systemctl enable --now docker
fi

if command -v ufw >/dev/null 2>&1 && sudo ufw status | grep -q "Status: active"; then
  sudo ufw allow 80/tcp
  sudo ufw allow 443/tcp
fi

# 6. Build and launch stack (Nginx reloads with new cert automatically)
echo "Building and starting containers..."
docker compose up -d --build
docker compose restart frontend

echo "Running database migrations..."
docker compose exec -T backend alembic upgrade head

# 7. Optional first-time roster seed & admin creation
read -r -p "Seed initial lab roster? (ONLY on a brand new empty DB) [y/N]: " DO_SEED
if [[ "${DO_SEED,,}" == "y" ]]; then
  docker compose exec backend python scripts/seed_demo_lab.py --reset
fi

read -r -p "Create or reset admin login password now? [Y/n]: " DO_ADMIN
if [[ "${DO_ADMIN,,}" != "n" ]]; then
  docker compose exec backend python scripts/create_admin.py
fi

# 8. Install a 1-click Desktop launcher + copy public CA cert for easy USB distribution
DESKTOP_DIR="${HOME}/Desktop"
if [[ -d "$DESKTOP_DIR" ]]; then
  cp "$CA_DIR/lab-root-ca.crt" "$DESKTOP_DIR/Lab-Root-CA-PUBLIC.crt"

  cat > "$DESKTOP_DIR/Lab-Schedule.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Lab Schedule Manager
Comment=Ensure the Lab Schedule server is running and open it in the browser
Exec=bash -c 'cd "$ROOT_DIR" && docker compose up -d && xdg-open "https://${LAB_IP}"'
Icon=text-calendar
Terminal=false
Categories=Office;
EOF
  chmod +x "$DESKTOP_DIR/Lab-Schedule.desktop"
  # Mark trusted on Ubuntu/GNOME desktops if gio is available
  if command -v gio >/dev/null 2>&1; then
    gio set "$DESKTOP_DIR/Lab-Schedule.desktop" metadata::trusted true 2>/dev/null || true
  fi
fi

echo ""
echo "=== Setup Complete ==="
echo "Local URL:      https://${LAB_IP}  (or https://${LAB_HOST}.local)"
echo "Public CA cert: $CA_DIR/lab-root-ca.crt (also copied to Desktop for trusting on staff devices)"
echo "NOTE: After trusting the CA, move $CA_DIR/lab-root-ca.key to a safe offline USB backup."