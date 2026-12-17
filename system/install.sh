#!/bin/bash
# One-time system setup for ST2110 Studio's PTP features.  Run:  sudo bash system/install.sh
#
# Installs:
#   /usr/local/bin/st2110-set-tai-offset      sets kernel TAI-UTC offset (37 s)
#   /usr/local/bin/st2110-ptp-discover        lists PTP grandmasters on all domains
#   /etc/systemd/system/st2110-ptp4l.service  ptp4l using /etc/st2110/ptp4l.conf (started by the app)
#   /etc/systemd/system/st2110-ptp-discover.service  (enabled at boot)
#   /etc/polkit-1/rules.d/50-st2110-studio.rules     lets $USER start/stop those units + timesyncd
#   /etc/st2110/                               owned by $USER so the app can write ptp4l.conf
# Undo with:  sudo bash system/uninstall.sh
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run with sudo"; exit 1; }
U="${SUDO_USER:?run via sudo from your user account}"
HERE="$(cd "$(dirname "$0")" && pwd)"
PTP4L="$(command -v ptp4l)" || { echo "ptp4l not found: install linuxptp first"; exit 1; }   # /usr/bin on Arch, /usr/sbin on Debian/Ubuntu/Mint

install -Dm755 "$HERE/st2110-set-tai-offset.py" /usr/local/bin/st2110-set-tai-offset
install -Dm755 "$HERE/st2110-ptp-discover.py"   /usr/local/bin/st2110-ptp-discover
install -d -o "$U" -m 755 /etc/st2110
[[ -f /etc/st2110/ptp4l.conf ]] || install -o "$U" -m 644 /dev/null /etc/st2110/ptp4l.conf

cat > /etc/systemd/system/st2110-ptp4l.service <<EOF
[Unit]
Description=ST2110 Studio PTP (ptp4l)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStartPre=/usr/local/bin/st2110-set-tai-offset
ExecStart=${PTP4L} -f /etc/st2110/ptp4l.conf -m
Restart=on-failure
RestartSec=2
EOF

cat > /etc/systemd/system/st2110-ptp-discover.service <<'EOF'
[Unit]
Description=ST2110 Studio PTP grandmaster discovery
After=network-online.target

[Service]
Type=simple
ExecStartPre=/usr/local/bin/st2110-set-tai-offset
ExecStart=/usr/local/bin/st2110-ptp-discover
Restart=always
RestartSec=2
NoNewPrivileges=yes
ProtectSystem=strict
ReadWritePaths=/run/st2110
RuntimeDirectory=st2110
RuntimeDirectoryPreserve=yes
CapabilityBoundingSet=CAP_NET_RAW CAP_SYS_TIME

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/polkit-1/rules.d/50-st2110-studio.rules <<EOF
// ST2110 Studio: let ${U} control PTP services without a password
polkit.addRule(function(action, subject) {
    if (action.id == "org.freedesktop.systemd1.manage-units" && subject.user == "${U}") {
        var unit = action.lookup("unit");
        if (unit == "st2110-ptp4l.service" || unit == "systemd-timesyncd.service")
            return polkit.Result.YES;
    }
});
EOF
chmod 644 /etc/polkit-1/rules.d/50-st2110-studio.rules

systemctl daemon-reload
systemctl enable --now st2110-ptp-discover.service
echo
echo "Done. Open ST2110 Studio > PTP to choose a role and press Apply."
