#!/bin/bash
# Takes the panel off the LAN again; port 80 is then as it was before. Run on the server: sudo bash uninstall.sh
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Run with sudo."; exit 1; }
rm -f /etc/nginx/sites-enabled/piauto /etc/nginx/sites-available/piauto
rm -f /var/www/piauto/piauto-offline.html /var/www/piauto/piauto-offline.json; rmdir /var/www/piauto || true
nginx -t && systemctl reload nginx
echo "REMOVED"
