#!/usr/bin/env bash
# run_tests.sh - phase-4 custom_validator for cockpit-guac-rdp.
# Non-zero exit fails the orchestrator's Test Execution phase. Runs where the
# repo sits; the Playwright portion is skipped (with a clear notice) if Cockpit
# or the test deps are unavailable, but the security/unit checks always run,
# and so does tests/installer_tests.sh: a staged (DESTDIR) install of a temp
# copy of this tree, run to completion, then --verify, .env placement and
# validation, requires.txt parsing, the bootstrap's venv decision and the
# pulse-bind plan. All non-root, nothing on the host touched. And
# tests/headless_nft_test.sh (I61), whose kernel half runs in a private netns.
set -Eeuo pipefail
SRC="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# The greps below name paths relative to the repo root; run from anywhere.
cd -- "$SRC"
fail=0

echo "== py_compile relay =="
python3 -m py_compile "$SRC"/relay/*.py "$SRC"/selkies/*.py "$SRC"/webrtc/*.py && echo "  ok" || { echo "  FAIL"; fail=1; }

echo "== relay unit tests (isolation, console gate, session tokens, allow-list, keepalive codec, registry, reaper) =="
( cd "$SRC/relay" && python3 -m unittest test_edy_rdp_relay test_session_registry test_control test_depcheck test_selfupdate test_edy_rdp_reaper ) \
  || { echo "  FAIL"; fail=1; }

echo "== Selkies broker unit + socket tests (issue/renew/attach, every deny case, rate limit, revocation, no secrets in logs) =="
( cd "$SRC/selkies" && python3 -W ignore -m unittest test_selkies_broker ) \
  || { echo "  FAIL"; fail=1; }

echo "== bridge X authority + abstract-socket test (I81; skipped if Xvfb/x11vnc/xauth absent) =="
python3 -W ignore "$SRC/tests/bridge_xauth_test.py" || { echo "  FAIL"; fail=1; }

echo "== bridge clipboard helper test (I85/I86; skipped if Xvfb/x11vnc/xauth/python-xlib absent) =="
python3 -W ignore "$SRC/tests/bridge_clip_test.py" || { echo "  FAIL"; fail=1; }

echo "== JS syntax (gjs if present) =="
if command -v gjs >/dev/null 2>&1; then
  for f in "$SRC"/*.js; do
    gjs -c "new Function(String.raw\`$(cat "$f")\`); print('ok');" >/dev/null 2>&1 \
      || echo "  note: $f did not load standalone (DOM code is covered by Playwright)"
  done
  echo "  checked"
else
  echo "  gjs not present; skipping standalone JS check"
fi

echo "== Session form schema (valid 2020-12 schema + its own meta-schema) =="
python3 -W ignore "$SRC/tests/session_schema_test.py" || { echo "  FAIL"; fail=1; }

echo "== Applications page: schemas, profile validator (shared corpus), admin catalog, per-app launcher =="
python3 -W ignore "$SRC/tests/apps_test.py" || { echo "  FAIL"; fail=1; }
echo "== 3390 door rotation: key off argv, handover helpers restarted (I130; stubs only) =="
python3 -W ignore "$SRC/tests/rotate_handover_test.py" || { echo "  FAIL"; fail=1; }

echo "== Installer: every imported selkies/edy_rdp_*.py module is in install.sh LIBS =="
python3 -W ignore "$SRC/tests/install_libs_test.py" || { echo "  FAIL"; fail=1; }

echo "== Shims: schema, shipped shims, loader, placeholder/path safety, privilege split, lock, idmap mount (mocked), sync fallback, VDF, golden modes =="
python3 -W ignore "$SRC/tests/shims_test.py" || { echo "  FAIL"; fail=1; }

echo "== Upstream patch queue: tool tests (fixture upstreams: every drift class, rebase classes, refresh gate, provenance) =="
python3 -W ignore "$SRC/tests/upstream_patches_test.py" || { echo "  FAIL"; fail=1; }

echo "== Upstream patch records vs the pinned trees (scripts/upstream-patches check: hashes, anchors, markers, diffs, probes) =="
python3 -W ignore "$SRC/scripts/upstream-patches" check --quiet || { echo "  FAIL"; fail=1; }

echo "== JS unit tests (keyboard remap: parenleft/parenright/less/greater/bar, incl. international layouts) =="
if command -v node >/dev/null 2>&1; then
  ( cd "$SRC" && node --test tests/js/*.test.js ) || { echo "  FAIL"; fail=1; }
else
  echo "  node not present; skipping JS unit tests"
fi

echo "== INVARIANT: guacd :4822 must be LOOPBACK-only (host-loopback + nft owner-gate design) =="
# guacd intentionally binds 127.0.0.1:4822 and is protected by the nftables owner-match,
# NOT by netns isolation. The regression to guard is a NON-loopback bind (0.0.0.0 / a LAN IP).
if ss -tln 2>/dev/null | awk '$4 ~ /:4822$/' | grep -vqE '(127\.0\.0\.1|\[::1\]):4822'; then
  echo "  FAIL: :4822 bound to a non-loopback address — I1/I7 violated"
  ss -tln 2>/dev/null | awk '$4 ~ /:4822$/{print "    "$0}'; fail=1
else
  echo "  ok: :4822 is loopback-only (or not up in this context)"
fi

echo "== DEPLOY-CONTRACT standing greps (section 4.4) =="
# Each must print nothing. These are cheap and they are the checks that catch a
# payload quietly growing a path back into a checkout.
g=0
# The verdict is "did grep PRINT anything", not grep's exit status: a listed
# path that does not exist (a directory a version has not grown yet) makes grep
# return 2 even when it also found a hit, and `if grep ...` would then read
# that hit as a pass. Output is the fact; the rc is not.
hits() { local h; h="$(grep -RIn --exclude-dir=.git "$@" 2>/dev/null || true)"
         [[ -z "$h" ]] || { printf '%s\n' "$h"; return 0; }; return 1; }
# 1. no shipped file names a source .env
if hits -e 'source/\.env' -e '"\.env"' -e "'\.env'" \
     -- relay/ bridge/ headless/ selkies/ rotate/ deskui/ extensions/ depcheck/ ./*.js ./*.sh; then
  echo "  FAIL a shipped file names a source .env"; g=1; fi
# 2. nothing resolves .env relative to itself
if hits -e 'dirname.*\.env' -e '__file__.*\.env' -e 'BASH_SOURCE.*\.env' \
     -- relay/ bridge/ headless/ selkies/ rotate/ deskui/ extensions/ lib/ bootstrap/ pulse/ depcheck/; then
  echo "  FAIL something resolves .env relative to itself"; g=1; fi
# The one true DEV location, and the RETIRED checkout-under-/opt this contract
# exists because of - assembled from named parts so that NEITHER appears as a
# literal anywhere in this file, including in this comment.
#
# These scripts ship into the payload. An audit whose own text matches its
# pattern is an audit with a permanent known exception, and an audit with a
# permanent known exception is one nobody runs a second time. So a recursive
# grep of a deployed tree for either root must come back completely empty,
# and the two lines below are what pay for that.
_ao=ai-orchestrator; _retired=git
DEV_ROOT="/srv/smb/share/sc/${_ao}-group/${_ao}-storage/projects"
RETIRED_ROOT="/opt/sc/${_retired}"
if hits -e "$DEV_ROOT" -e "$RETIRED_ROOT" \
     -- ./*.js ./*.json ./*.html .envdefault systemd/ hardening/ relay/ bridge/ \
        headless/ selkies/ rotate/ deskui/ extensions/ lib/ bootstrap/ pulse/ depcheck/ \
        requires.txt requirements.txt; then
  echo "  FAIL a shipped file hardcodes a development or retired root"; g=1; fi
# PAGE_DIRS must be installed as REAL directories of per-file links. cockpit-ws
# serves a symlinked file but returns 404 for anything requested through a
# symlinked DIRECTORY, with nothing logged -- the page loads, then dies on the
# first reference to what the directory held. A clean Rocky 9 install reproduced
# it: every per-file link served 200 while guacamole-common-js/all.min.js served
# 404 and the page threw "ReferenceError: Guacamole is not defined".
if ! grep -q 'link_dir  *"\$SRC/\$f"' install.sh; then
  echo "  FAIL install.sh does not install PAGE_DIRS via link_dir"; g=1; fi
if grep -qE 'for f in "\$\{PAGE\[@\]\}" "\$\{PAGE_DIRS\[@\]\}"; do link_one' install.sh; then
  echo "  FAIL install.sh symlinks PAGE_DIRS as if they were files"; g=1; fi
if ! grep -q 'is a directory symlink' install.sh; then
  echo "  FAIL install.sh lost its post-install directory-symlink assertion"; g=1; fi
# every unit template renders with no placeholder left over. A '@WORD@' inside a
# '#' comment (e.g. the @DEFAULT_MONITOR@ pulse token a note names) is documentation,
# not a placeholder the renderer consumes, so scan only the directive lines.
for u in systemd/*.in; do
  [ -e "$u" ] || continue
  if sed -e 's|@PAYLOAD@|/x|g' -e 's|@INSTALL_PATH@|/x|g' -e 's|@ENV_FILE@|/x/.env|g' \
         -e 's|@LIBEXEC@|/usr/libexec/edy-rdp|g' -e 's|@SBIN@|/usr/local/sbin|g' "$u" \
     | grep -v '^[[:space:]]*#' | grep -q '@[A-Z_]\+@'; then
    echo "  FAIL $u has a placeholder no renderer substitutes"; g=1; fi
done
# desktop-UI control invariants. The helper is privileged, so these guard the two
# properties that keep it safe: it runs only a FIXED action enum (never an arbitrary
# systemctl), and every WRITE is fail-closed behind the EDY_RDP_DESKUI_ENABLE opt-in.
if ! grep -qE 'enable\|disable\|start\|stop\)' deskui/edy-rdp-deskui.sh; then
  echo "  FAIL edy-rdp-deskui lost its fixed action-enum validation"; g=1; fi
if ! grep -q 'EDY_RDP_DESKUI_ENABLE' deskui/edy-rdp-deskui.sh; then
  echo "  FAIL edy-rdp-deskui lost its EDY_RDP_DESKUI_ENABLE opt-in gate"; g=1; fi
# the relay may only START the deskui unit family if polkit grants it
if ! grep -q 'edy-rdp-deskui@' hardening/edy-rdp-headless.rules; then
  echo "  FAIL polkit rule does not grant edy-relay the edy-rdp-deskui@ unit family"; g=1; fi
# the template units the relay starts on demand must be placed by a clean install
for u in edy-rdp-deskui@.service edy-rdp-unlock@.service edy-rdp-waylandvnc@.service; do
  if ! grep -q "$u" install.sh; then
    echo "  FAIL install.sh does not place $u (relay starts it; clean installs would 'Unit not found')"; g=1; fi
done
# install.sh's own pre-flight, which IS the completeness gate. Only the
# pre-flight half gates the tests: the "installed state" half describes the host
# this happens to run on, and a source tree is not wrong because a machine has
# not been deployed to yet. A FATAL means the gate refused the SOURCE.
#
# And the gate must have RUN TO ITS END. From 1.3.0 to 1.3.2 the pre-flight
# died after "ok 3b." with rc=1 and no message (check 5's grep pipeline under
# set -e; KNOWN_ISSUES I41), and this grep for '^FATAL' alone read that silence
# as a pass. Check 9 is the last pre-flight line, so its ok line is the proof
# the whole gate ran; its absence is a FAIL whatever else was printed.
gate_out="$(./install.sh --verify 2>&1 || true)"
if printf '%s\n' "$gate_out" | grep -q '^FATAL'; then
  printf '%s\n' "$gate_out" | grep -A2 '^FATAL' | sed 's/^/    /'
  echo "  FAIL install.sh's pre-flight refuses this source tree"; g=1
fi
if ! printf '%s\n' "$gate_out" | grep -qF 'ok   9.'; then
  printf '%s\n' "$gate_out" | tail -n 4 | sed 's/^/    /'
  echo "  FAIL install.sh's pre-flight did not complete (silent abort - I41)"; g=1
fi
if ((g)); then echo "  FAIL"; fail=1; else echo "  ok"; fi

echo "== installer / env / requires / bootstrap / pulse-bind =="
# tests/installer_tests.sh: staged install + --verify roundtrip out of a temp
# copy (the I41 regression test), .env placement/reconcile/refusal, the requires
# lib, the bootstrap's venv path with a wheel the test builds, pulse-bind --check.
bash "$SRC/tests/installer_tests.sh" || { echo "  FAIL"; fail=1; }

echo "== headless session-port firewall: stateful rule + reserved ports (I61) =="
# tests/headless_nft_test.sh: the shipped nft rule accepts ct established,related
# before a NEW-only drop, install.sh ships/replaces/removes it and the sysctl
# drop-in, and - inside a throwaway unprivileged user+net namespace, never the
# host's - the kernel lets a reply to an outbound connection from 33005 through,
# still drops a new off-box connection to a session port, and the 1.10.6 rule
# reproduces the incident. The kernel half SKIPs where userns are unavailable.
bash "$SRC/tests/headless_nft_test.sh" || { echo "  FAIL"; fail=1; }

echo "== WebRTC transport (1.26.0): STUN parser, forwarder, control protocol, nft/unit/installer consistency; kernel guard in a private netns =="
python3 -W ignore -m unittest "$SRC/tests/webrtc_test.py" || { echo "  FAIL"; fail=1; }
bash "$SRC/tests/webrtc_nft_test.sh" || { rc=$?; [[ $rc -eq 77 ]] || { echo "  FAIL"; fail=1; }; }

echo "== headless state dir (renamed relay group) + refusal reason =="
bash "$SRC/tests/headless_state_dir_test.sh" || { echo "  FAIL"; fail=1; }

echo "== Playwright end-to-end (external harness, if present) =="
# The browser suite lives in the working-tree harness cockpit-e2e/ (outside this
# repo, since it needs a live Cockpit + a throwaway test user). Point E2E_DIR at it
# to run it here; otherwise it is skipped (the security/unit checks above still gate).
E2E_DIR="${E2E_DIR:-$SRC/../../cockpit-e2e}"
if [[ -d "$E2E_DIR/node_modules" ]] && command -v npx >/dev/null 2>&1; then
  ( cd "$E2E_DIR" && npx playwright test --reporter=line ) || { echo "  FAIL"; fail=1; }
else
  echo "  SKIP: no Playwright harness at \$E2E_DIR ($E2E_DIR)"
  echo "        (run manually: cd <cockpit-e2e> && npx playwright test)"
fi

if ((fail)); then echo "RESULT: FAIL"; exit 1; fi
echo "RESULT: PASS"
