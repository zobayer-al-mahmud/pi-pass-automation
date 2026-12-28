#!/bin/bash
# Takes the panel off the LAN again. Run on the server: sudo bash uninstall.sh [port] [the same address as for install.sh]
set -euo pipefail
PORT=${1:-8750}; ALSO=${2:-}; [ "$(id -u)" = 0 ] || { echo "Run with sudo."; exit 1; }
rm -f /etc/nginx/sites-enabled/piauto /etc/nginx/sites-available/piauto
rm -f /var/www/piauto/piauto-offline.html /var/www/piauto/piauto-offline.json; rmdir /var/www/piauto || true
nginx -t && systemctl reload nginx
for net in 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 $ALSO; do ufw delete allow from $net to any port "$PORT" proto tcp || true; done
echo "REMOVED"
