#!/bin/sh
# Create .env with fresh random secrets. Never overwrites an existing file.
set -eu
cd "$(dirname "$0")/.."
umask 077
if [ -e .env ]; then
  echo ".env already exists; leaving it alone." >&2
  exit 1
fi
cat > .env <<EOF
POSTGRES_PASSWORD=$(openssl rand -hex 24)
# Encrypts stored secrets. Keep a copy somewhere safe: without it they cannot be recovered.
TRADING_MASTER_KEY=$(openssl rand -base64 32)

# On a server with a domain name, uncomment these to get HTTPS automatically.
# SITE_ADDRESS=trading.example.com
# HTTP_BIND=0.0.0.0:80
# HTTPS_BIND=0.0.0.0:443
EOF
echo "Created .env"
