#!/bin/bash
# Removes everything system/install.sh added and turns NTP back on.  Run:  sudo bash system/uninstall.sh
set -uo pipefail
[[ $EUID -eq 0 ]] || { echo "Run with sudo"; exit 1; }
systemctl disable --now st2110-ptp4l.service st2110-ptp-discover.service 2>/dev/null
rm -f /etc/systemd/system/st2110-ptp4l.service /etc/systemd/system/st2110-ptp-discover.service \
      /etc/polkit-1/rules.d/50-st2110-studio.rules \
      /usr/local/bin/st2110-set-tai-offset /usr/local/bin/st2110-ptp-discover
rm -rf /etc/st2110 /run/st2110
systemctl daemon-reload
systemctl start systemd-timesyncd.service
echo "Removed. NTP (systemd-timesyncd) is running again."
