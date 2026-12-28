#!/bin/sh
# Installs octofand as a systemd service.  Run as root: sudo ./install.sh
set -eu
[ "$(id -u)" -eq 0 ] || { echo "run as root: sudo $0" >&2; exit 1; }
here=$(cd "$(dirname "$0")" && pwd)
install -m 0755 "$here/octofand.py" /usr/local/sbin/octofand
install -m 0644 "$here/octofand.service" /etc/systemd/system/octofand.service
install -d /usr/local/share/doc/octofand
install -m 0644 "$here/README.md" "$here/docs/PROTOCOL.md" /usr/local/share/doc/octofand/
if [ ! -e /etc/octofand.conf ]; then
    /usr/local/sbin/octofand print-config > /etc/octofand.conf
    echo "wrote default /etc/octofand.conf"
else
    echo "kept existing /etc/octofand.conf"
fi
systemctl daemon-reload
systemctl enable octofand.service
systemctl restart octofand.service
sleep 3
systemctl --no-pager --lines=8 status octofand.service || true
