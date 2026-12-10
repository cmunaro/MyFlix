#!/bin/sh
set -eu

caddy run --config /etc/caddy/Caddyfile --adapter caddyfile &
server=$!
trap 'kill -TERM "$server" 2>/dev/null || true; wait "$server" || true; exit 0' TERM INT

root=/data/caddy/pki/authorities/local/root.crt
while [ ! -s "$root" ]; do
    kill -0 "$server" 2>/dev/null || { wait "$server"; exit 1; }
    sleep 1
done

# Only the public CA goes in the volume shared with MyFlix.
destination=/run/myflix-spotify-ca
pending=$(mktemp "$destination/.root.crt.XXXXXX")
cp "$root" "$pending"
chmod 644 "$pending"
mv -f "$pending" "$destination/root.crt"

wait "$server"
