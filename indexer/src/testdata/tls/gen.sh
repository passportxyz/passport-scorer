#!/bin/bash
# Regenerates the certificates the TLS tests read. Keys are thrown away.
# Valid for 100 years; the expiry tests move the clock instead.
set -euo pipefail
cd "$(dirname "$0")"
keys=$(mktemp -d)
trap 'rm -rf "$keys"' EXIT

ca() { # name subject
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 36500 \
    -keyout "$keys/$1.key" -out "$1.pem" -subj "/CN=$2" 2>/dev/null
}
server() { # name ca san
  openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes \
    -keyout "$keys/$1.key" -out "$keys/$1.csr" -subj "/CN=test-server" 2>/dev/null
  printf 'basicConstraints=CA:FALSE\nextendedKeyUsage=serverAuth\nsubjectAltName=%s\n' "$3" >"$keys/$1.ext"
  openssl x509 -req -in "$keys/$1.csr" -CA "$2.pem" -CAkey "$keys/$2.key" -CAcreateserial \
    -CAserial "$keys/$2.srl" -days 36500 -extfile "$keys/$1.ext" -out "$1.pem" 2>/dev/null
}

ca ca "Indexer Test CA"
ca other-ca "Other Test CA"
server named ca "DNS:db.example.internal"
server trailing-dot ca "DNS:db.example.internal."
server other-ca-signed other-ca "DNS:db.example.internal"
