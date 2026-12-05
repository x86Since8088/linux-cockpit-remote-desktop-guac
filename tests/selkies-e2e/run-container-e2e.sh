#!/bin/bash
# Throwaway-container end-to-end for the optional Selkies streaming. Never touches the host's install.
#   tests/selkies-e2e/run-container-e2e.sh [--keep] [--deb FILE] [--shots DIR]
# Needs: rootless podman, localhost/cockpit-demo-base:26.04 (Ubuntu 26.04 + Cockpit 360 + systemd),
# Playwright for node (PW_MODULE=/path/to/node_modules/playwright), network inside the container for
# `apt-get install xterm xfonts-base`, and the pinned Selkies .deb (downloaded + SHA-256-verified by deploy.sh
# unless --deb names a local copy, which deploy.sh verifies against the same pin).
set -Eeuo pipefail
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"; SRC="$(cd -- "$HERE/../.." && pwd)"
C="${CONTAINER:-guacsel-e2e}"; PORT="${PORT:-19888}"; KEEP=0; DEB=""; SHOTS="${OUT:-$HERE/shots}"
while (($#)); do case "$1" in --keep) KEEP=1; shift;; --deb) DEB="$2"; shift 2;; --shots) SHOTS="$2"; shift 2;; *) echo "unknown $1" >&2; exit 2;; esac; done
cleanup() { ((KEEP)) || podman rm -f "$C" >/dev/null 2>&1 || true; }
trap cleanup EXIT
podman rm -f "$C" >/dev/null 2>&1 || true
# cockpit published on 127.0.0.1 only; 2 CPUs / 3 GB; slirp4netns; systemd inside
podman run -d --name "$C" --label cc.owner=guac-selkies-e2e --systemd=always --network slirp4netns \
    --cpus 2 --memory 3g -p "127.0.0.1:$PORT:9090" localhost/cockpit-demo-base:26.04 >/dev/null
for _ in $(seq 30); do podman exec "$C" systemctl is-system-running 2>/dev/null | grep -qE 'running|degraded' && break; sleep 1; done
x() { podman exec "$C" bash -c "$1"; }
x 'apt-get update >/dev/null 2>&1; apt-get install -y xterm xfonts-base fonts-dejavu-core >/dev/null 2>&1; for u in alice bob; do id $u >/dev/null 2>&1 || { useradd -m -s /bin/bash $u; echo "$u:DemoPass-2024" | chpasswd; }; done'
podman cp "$SRC" "$C:/root/src"
[[ -n "$DEB" ]] && podman cp "$DEB" "$C:/root/selkies.deb"
x "cd /root/src && ./deploy.sh --with-users --with-selkies ${DEB:+--selkies-pkg /root/selkies.deb} 2>&1 | tail -8"
# Nested rootless-podman systemd cannot install seccomp filters for a User= unit: neutralise ONLY those
# three directives here (they are exercised on a real host, not in this container).
x 'mkdir -p /etc/systemd/system/edy-rdp-selkies@.service.d
printf "[Service]\nRestrictSUIDSGID=no\nLockPersonality=no\nRestrictAddressFamilies=\n" > /etc/systemd/system/edy-rdp-selkies@.service.d/nested-container.conf'
# test settings: both users may use the plugin; a 30 s key (renewed every 15 s); one application (xterm) so typing is observable
x 'usermod -aG cockpit-guac-rdp alice; usermod -aG cockpit-guac-rdp bob
sed -i "s/^EDY_RDP_SELKIES_AUTH_TTL=.*/EDY_RDP_SELKIES_AUTH_TTL=30/; s/^EDY_RDP_SELKIES_SESSION=.*/EDY_RDP_SELKIES_SESSION=xterm/" /opt/cockpit-guac-rdp/.env
systemctl daemon-reload; systemctl restart edy-rdp-selkies-broker.service 2>/dev/null || systemctl restart edy-rdp-selkies.socket'
podman cp "$HERE/bclient.py" "$C:/tmp/bclient.py"
CONTAINER="$C" PORT="$PORT" OUT="$SHOTS" node "$HERE/selkies_e2e.js"
