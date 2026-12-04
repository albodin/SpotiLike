#!/usr/bin/env bash
# Install or update SpotiLike on Raspberry Pi OS Lite, Bookworm or newer:
#
#   curl -fsSL https://raw.githubusercontent.com/albodin/SpotiLike/main/deploy/install.sh | sudo bash
#
# or from a copy of the repository:  sudo ./deploy/install.sh
# Options (after "sudo bash -s --" when piped): --hostname NAME, --no-wifi-setup, --keep-bluetooth
# Re-running keeps the state in /var/lib/spotilike.
set -euo pipefail

SOURCE_URL="${SPOTILIKE_SOURCE:-https://github.com/albodin/SpotiLike/archive/refs/heads/main.tar.gz}"

say() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[33mWARNING:\033[0m %s\n' "$*" >&2; }
die() { printf '\033[31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

# Everything runs inside main() so that a piped install is read completely before it starts.
main() {
    local HOSTNAME_WANTED="" WIFI_SETUP=1 KEEP_BLUETOOTH=0
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --hostname) HOSTNAME_WANTED="${2:?--hostname needs a value}"; shift 2 ;;
            --no-wifi-setup) WIFI_SETUP=0; shift ;;
            --keep-bluetooth) KEEP_BLUETOOTH=1; shift ;;
            -h|--help)
                echo "Options: --hostname NAME, --no-wifi-setup, --keep-bluetooth"
                exit 0
                ;;
            *) die "Unknown option: $1" ;;
        esac
    done

    [[ $EUID -eq 0 ]] || die "Run it with sudo."
    command -v apt-get >/dev/null || die "This installer is for Raspberry Pi OS / Debian."

    local SRC=""
    if [[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]]; then
        SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
    fi
    if [[ ! -f "$SRC/spotilike/__main__.py" ]]; then
        say "Downloading SpotiLike"
        DOWNLOAD_DIR="$(mktemp -d)"
        trap 'rm -rf "$DOWNLOAD_DIR"' EXIT
        SRC="$DOWNLOAD_DIR"
        curl -fsSL "$SOURCE_URL" | tar -xz -C "$SRC" --strip-components=1
        [[ -f "$SRC/spotilike/__main__.py" ]] || die "The download doesn't contain SpotiLike."
    fi

    if [[ $WIFI_SETUP -eq 1 ]] && ! systemctl is-active --quiet NetworkManager; then
        warn "NetworkManager isn't running, so Wi-Fi setup is disabled. It needs Bookworm or newer."
        WIFI_SETUP=0
    fi

    say "Installing packages"
    local PACKAGES=(python3 python3-aiohttp python3-serial iproute2 avahi-daemon unattended-upgrades)
    if [[ $WIFI_SETUP -eq 1 ]]; then
        PACKAGES+=(dnsmasq-base polkitd)
    fi
    apt-get update -q </dev/null
    DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends "${PACKAGES[@]}" </dev/null
    python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || die "Python 3.11 or newer is required."

    say "Creating the spotilike service user"
    if ! id spotilike >/dev/null 2>&1; then
        useradd --system --user-group --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin spotilike
    fi
    install -d -o spotilike -g spotilike -m 700 /var/lib/spotilike

    say "Copying the app to /opt/spotilike"
    install -d -m 755 /opt/spotilike
    rm -rf /opt/spotilike/spotilike
    cp -r "$SRC/spotilike" /opt/spotilike/
    cp "$SRC/README.md" /opt/spotilike/ 2>/dev/null || true
    find /opt/spotilike -name '__pycache__' -prune -exec rm -rf {} +
    chown -R root:root /opt/spotilike
    chmod -R u=rwX,go=rX /opt/spotilike
    python3 -m compileall -q /opt/spotilike/spotilike  # the service can't write bytecode itself

    say "Installing the system service"
    install -m 644 "$SRC/deploy/spotilike.service" /etc/systemd/system/spotilike.service
    local ARGS="--port 80 --https-port 443"
    if [[ $WIFI_SETUP -eq 1 ]]; then
        ARGS="$ARGS --wifi-setup"
        install -m 644 "$SRC/deploy/50-spotilike-networkmanager.rules" /etc/polkit-1/rules.d/50-spotilike-networkmanager.rules
        install -d -m 755 /etc/NetworkManager/dnsmasq-shared.d
        install -m 644 "$SRC/deploy/captive-portal.conf" /etc/NetworkManager/dnsmasq-shared.d/spotilike-captive-portal.conf
    else
        rm -f /etc/polkit-1/rules.d/50-spotilike-networkmanager.rules \
              /etc/NetworkManager/dnsmasq-shared.d/spotilike-captive-portal.conf
    fi
    cat > /etc/default/spotilike <<EOF
# Arguments for spotilike.service; see python3 -m spotilike --help
SPOTILIKE_ARGS="$ARGS"
EOF

    if [[ -n "$HOSTNAME_WANTED" || "$(hostname)" == "raspberrypi" ]]; then
        local NEW_NAME="${HOSTNAME_WANTED:-spotilike}"
        say "Setting hostname to $NEW_NAME"
        if command -v raspi-config >/dev/null; then
            raspi-config nonint do_hostname "$NEW_NAME"
        else
            hostnamectl set-hostname "$NEW_NAME"
            sed -i "s/^127\.0\.1\.1\s.*/127.0.1.1\t$NEW_NAME/" /etc/hosts
        fi
        systemctl restart avahi-daemon || true
    fi
    systemctl enable --now avahi-daemon >/dev/null 2>&1 || true

    say "Turning on automatic security updates"
    cat > /etc/apt/apt.conf.d/20auto-upgrades <<'EOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
EOF

    local NEEDS_REBOOT=0
    if [[ $KEEP_BLUETOOTH -eq 0 ]]; then
        say "Turning off Bluetooth"
        local CONFIG_TXT=/boot/firmware/config.txt
        [[ -f $CONFIG_TXT ]] || CONFIG_TXT=/boot/config.txt
        if [[ -f $CONFIG_TXT ]] && ! grep -q '^dtoverlay=disable-bt' "$CONFIG_TXT"; then
            printf '\n[all]\ndtoverlay=disable-bt\n' >> "$CONFIG_TXT"
            NEEDS_REBOOT=1
        fi
        systemctl disable --now hciuart.service bluetooth.service >/dev/null 2>&1 || true
    fi

    say "Starting SpotiLike"
    systemctl daemon-reload
    systemctl enable spotilike.service >/dev/null
    systemctl restart spotilike.service

    if sshd -T 2>/dev/null | grep -qi '^passwordauthentication yes'; then
        warn "SSH accepts passwords: use a strong one, or switch to an SSH key."
    fi

    local SETUP_INFO
    SETUP_INFO="$(cd /opt/spotilike && runuser -u spotilike -- env STATE_DIRECTORY=/var/lib/spotilike \
        PYTHONPATH=/opt/spotilike python3 -m spotilike --print-setup-info)"

    say "Done"
    cat <<EOF
Open http://$(hostname).local/ on a phone or computer on the same Wi-Fi and pair it with the button.

Holding the button for 5 s starts the Wi-Fi setup hotspot:
$SETUP_INFO

Create an app in the Spotify developer dashboard with both Redirect URIs:
  https://$(hostname).local/callback
  http://127.0.0.1:9000
and paste its Client ID into the SpotiLike page. The app's owner needs Spotify
Premium; other accounts go under User Management.

Logs: journalctl -u spotilike -f
EOF
    if [[ $NEEDS_REBOOT -eq 1 ]]; then
        echo
        echo "Reboot once to finish turning off Bluetooth:  sudo reboot"
    fi
}

main "$@"
