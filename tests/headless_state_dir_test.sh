#!/bin/bash
# The headless/waylandvnc state dirs must exist for the relay group that really exists (cockpit-guac-rdp; the old
# edy-rdp name made `install -d` fail silently, so the refusal reason <uid>.err was never written or readable).
SRC="$(cd "$(dirname "$0")/.." && pwd)"
fail=0
chk() { if ! "$@"; then echo "  FAIL: $*"; fail=1; fi; }
chk grep -qE '^d +/run/edy-rdp/headless +0750 +root +cockpit-guac-rdp' "$SRC/systemd/edy-rdp-tmpfiles.conf"
chk grep -qE '^d +/run/edy-rdp/waylandvnc +0750 +root +cockpit-guac-rdp' "$SRC/systemd/edy-rdp-tmpfiles.conf"
for f in headless/edy-rdp-headless-start.sh waylandvnc/edy-rdp-waylandvnc-start.sh; do
  if grep -nE '(-g|chgrp) +edy-rdp( |$)' "$SRC/$f"; then echo "  FAIL: $f still names the renamed group edy-rdp"; fail=1; fi
  chk grep -q 'GRP=${EDY_RDP_GROUP:-cockpit-guac-rdp}' "$SRC/$f"
done
# behaviour: a seat-desktop refusal creates the state dir (fake install: only the real group name works) and
# writes the human reason to <uid>.err inside it.
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
mkdir -p "$T/bin"
printf '#!/bin/bash\ncase "$1" in -un) echo testuser;; *) /usr/bin/id "$@";; esac\n' > "$T/bin/id"
printf '#!/bin/bash\nexit 0\n' > "$T/bin/loginctl"
printf '#!/bin/bash\necho "4242 /usr/bin/gnome-shell --mode=ubuntu"\n' > "$T/bin/pgrep"
printf '#!/bin/bash\nexit 0\n' > "$T/bin/chgrp"
printf '#!/bin/bash\nexit 0\n' > "$T/bin/usermod"
cat > "$T/bin/install" <<'EOF'
#!/bin/bash
g=""; dir=""
while [ $# -gt 0 ]; do case "$1" in -g) g=$2; shift;; -o|-m) shift;; -d) ;; *) dir=$1;; esac; shift; done
[ "$g" = cockpit-guac-rdp ] || { echo "install: invalid group '$g'" >&2; exit 1; }
mkdir -p "$dir"
EOF
chmod +x "$T"/bin/*
sed -e "s|^STATE=/run/edy-rdp/headless|STATE=$T/state|" "$SRC/headless/edy-rdp-headless-start.sh" > "$T/start.sh"
PATH="$T/bin:$PATH" bash "$T/start.sh" 1000 >"$T/out" 2>&1; rc=$?
[ "$rc" = 3 ] || { echo "  FAIL: refusal exit code $rc, expected 3"; sed 's/^/    /' "$T/out"; fail=1; }
if ! grep -q 'logged into the physical desktop on this machine as testuser' "$T/state/1000.err" 2>/dev/null; then
  echo "  FAIL: the refusal reason was not written to the state dir"; sed 's/^/    /' "$T/out"; fail=1
fi
[ "$fail" = 0 ] && echo "  headless state dir + refusal reason: ok"
exit $fail
