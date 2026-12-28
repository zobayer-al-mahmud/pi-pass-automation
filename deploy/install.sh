#!/bin/bash
# Publishes the panel on the LAN over HTTP on a port of its own. Run on the server:
#   sudo bash install.sh [port] [one more address that may use it, e.g. of a router other offices come through]
# Writes one nginx site (an earlier version of it is replaced) and opens that port for private networks and that address only.
# The other applications are not changed. When nginx refuses the settings, everything is undone.
set -euo pipefail
PORT=${1:-8750}; ALSO=${2:-}
[[ -z $ALSO || $ALSO =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || { echo "That is not one IPv4 address: $ALSO"; exit 1; }
[[ $PORT =~ ^[0-9]+$ && $PORT -ge 1024 && $PORT -le 65535 ]] || { echo "That is not a port from 1024 to 65535."; exit 1; }
[ "$(id -u)" = 0 ] || { echo "Run with sudo."; exit 1; }
HERE=$(cd "$(dirname "$0")" && pwd); SITE=/etc/nginx/sites-available/piauto; LINK=/etc/nginx/sites-enabled/piauto
if ! grep -qs "listen $PORT;" "$SITE" && ss -ltnH | awk '{print $4}' | grep -qE ":$PORT$"; then echo "Port $PORT is in use."; exit 1; fi

nginx -t -q || { echo "The nginx settings already have an error. Nothing was changed."; exit 1; }
BACKUP=/var/backups/piauto; mkdir -p "$BACKUP"; chmod 700 "$BACKUP"
SAVED="$BACKUP/nginx-$(date +%Y%m%d-%H%M%S).tar.gz"; tar -czf "$SAVED" -C /etc nginx; echo "nginx settings saved in $SAVED"
OLD=$(mktemp); HAD=0; if [ -e "$SITE" ]; then cp "$SITE" "$OLD"; HAD=1; fi
undo() {
  if [ $HAD = 1 ]; then cp "$OLD" "$SITE"; else rm -f "$SITE" "$LINK"; fi
  nginx -t -q && systemctl reload nginx
  echo "NOT installed ($1). The earlier settings are back."; exit 1
}
install -d -m 755 /var/www/piauto
install -m 644 "$HERE/piauto-offline.html" "$HERE/piauto-offline.json" /var/www/piauto/
sed -e "s#__PORT__#$PORT#g" "$HERE/nginx-piauto.conf" > "$SITE"; chmod 644 "$SITE"
ln -sfn "$SITE" "$LINK"
nginx -t || undo "nginx refuses the settings"
systemctl reload nginx || undo "nginx could not be reloaded"
if ufw status | grep -q "^Status: active"; then
  for net in 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 $ALSO; do ufw allow from $net to any port "$PORT" proto tcp comment piauto; done
fi
sleep 2
curl -s -o /dev/null -m 15 -w "the panel answers on port $PORT with %{http_code} (200 = connected to the PC, 503 = PC not connected yet)\n" "http://127.0.0.1:$PORT/login"
echo "INSTALLED on port $PORT"
