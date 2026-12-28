#!/bin/bash
# Publishes the panel on the LAN over HTTP, port 80. Run on the server:
#   sudo bash install.sh <this server's address> [address of the application that already uses port 80]
# Adds one nginx site. No existing file is changed and no firewall rule is needed (port 80 is open already).
# The other application is asked before and after; when its answer changes, everything is undone.
set -euo pipefail
HOST=${1:?"Usage: sudo bash install.sh <address> [127.0.0.1:4000]"}; OTHER=${2:-127.0.0.1:4000}
[[ $HOST =~ ^[A-Za-z0-9.-]+$ && $OTHER =~ ^[A-Za-z0-9.-]+:[0-9]+$ ]] || { echo "That is not an address."; exit 1; }
[ "$(id -u)" = 0 ] || { echo "Run with sudo."; exit 1; }
HERE=$(cd "$(dirname "$0")" && pwd); SITE=/etc/nginx/sites-available/piauto; LINK=/etc/nginx/sites-enabled/piauto
ask() { for p in /health /config /socket.io/ /no-such-page; do curl -s -o /dev/null -m 10 -w "$p %{http_code};" -H "Host: $HOST" "http://127.0.0.1$p" || true; done; }

nginx -t -q || { echo "The nginx settings already have an error. Nothing was changed."; exit 1; }
BEFORE=$(ask); echo "other application before: $BEFORE"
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
sed -e "s#__HOST__#$HOST#g" -e "s#__OTHER__#$OTHER#g" "$HERE/nginx-piauto.conf" > "$SITE"; chmod 644 "$SITE"
ln -sfn "$SITE" "$LINK"
nginx -t || undo "nginx refuses the settings"
systemctl reload nginx || undo "nginx could not be reloaded"
sleep 2
AFTER=$(ask); echo "other application after:  $AFTER"
[ "$BEFORE" = "$AFTER" ] || undo "the other application answers differently"
echo "nginx starts with the server: $(systemctl is-enabled nginx)"
curl -s -o /dev/null -m 15 -H "Host: $HOST" -w "the panel answers with %{http_code} (200 = connected to the PC, 503 = PC not connected yet)\n" http://127.0.0.1/login
echo "INSTALLED: http://$HOST"
