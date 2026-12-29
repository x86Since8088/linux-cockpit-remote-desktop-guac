#!/usr/bin/env bash
#
# deploy.sh - the real deployment of cockpit-guac-rdp onto a host.
#
#   ./deploy.sh                       copy -> /opt/cockpit-guac-rdp, run the installed
#                                     install.sh (which places/validates .env). Enables NOTHING.
#   ./deploy.sh --with-users          also create the cockpit-guac-rdp group + edy-relay user
#   ./deploy.sh --with-deps           also install the OS prerequisites
#   ./deploy.sh --with-image          also pre-pull the pinned guacd image
#   ./deploy.sh --with-units          also ENABLE AND START the units
#   ./deploy.sh --all                 all four of the above
#   ./deploy.sh --with-selkies        opt-in: install the PINNED Selkies release (2.3.0) from its
#                                     official GitHub release (SHA-256 hard-coded in this script,
#                                     verified BEFORE install; a mismatch refuses) and enable the
#                                     Selkies broker socket, which adds "Streaming: Selkies" to the
#                                     Isolated session. NOT in --all; without it nothing changes.
#                                     [--selkies-pkg FILE: use a downloaded package, still verified]
#   ./deploy.sh --with-webrtc         opt-in: enable the WebRTC transport of the Selkies desktop (docs/SELKIES.md): the host-only
#                                     interface edywrtc0 + nft guard of UDP 34900-34963 (edy-rdp-webrtc-net) and the unprivileged
#                                     forwarder (edy-rdp-webrtc-fwd). Needs EDY_RDP_WEBRTC_LISTEN_ADDRS in .env (this host's own
#                                     addresses that clients open Cockpit on); refuses without it. NOT in --all.
#   ./deploy.sh --with-locked-remote-desktop   opt-in: install+enable the "Allow
#                                     Locked Remote Desktop" extension for the
#                                     invoking user (remote-unlock the locked
#                                     screen; NOT in --all -- security tradeoff,
#                                     see docs/LOCKED-REMOTE-DESKTOP.md)
#   ./deploy.sh --install-to /srv/x   deploy somewhere else (absolute, recorded)
#   ./deploy.sh --wheels /path/dir    vendor these .whl files instead of `pip download`
#                                     (a host without index access; only matters once
#                                     requirements.txt names something)
#   ./deploy.sh --verify              check a deployed host, write nothing
#   ./deploy.sh --uninstall           run the installed install.sh --uninstall
#   ./deploy.sh --remove              ALSO delete the deployed payloads
#
# WHY THE FLAGS
#   This project brings up a container, a relay daemon, an nftables table that
#   decides who may reach guacd, a polkit rule and a D-Bus policy. A deployment
#   that silently started all of that is not a deployment anyone should run
#   twice. Copying files and rendering units is safe and is the default; changing
#   what this host is RUNNING is opt-in, per flag, and named in the output.
#   ONE exception, named in the output too: an edy-rdp-firewall.service that is
#   ALREADY active is reloaded (atomically) on every deploy, so the rules and the
#   reserved ports this deploy just installed are the ones in force (I61).
#
#   install.sh does none of it. It runs in both the dev and the deployed role,
#   and a dev install that enabled edy-rdp-relay.service would put two relays on
#   one host fighting over one socket and one firewall table.
#
# Self-contained on purpose: no shared framework, nothing sourced from outside
# this directory. This repo is cloned on its own.
set -Eeuo pipefail

SELF="$(readlink -f -- "${BASH_SOURCE[0]}")"
SRC="$(cd -- "$(dirname -- "$SELF")" && pwd)"

# ONE declaration, and it is install.sh's. Sourced, never restated.
eval "$(sed -n '/^# BEGIN-MANIFEST/,/^# END-MANIFEST/p' "$SRC/install.sh")"
[[ -n "${PROJECT:-}" && ${#PAGE[@]} -gt 0 && ${#UNITS[@]} -gt 0 ]] \
    || { echo "FATAL could not read the manifest out of $SRC/install.sh" >&2; exit 1; }
# The same two libs install.sh and the start-time bootstrap run: ONE .env
# grammar (the secret-shape rule used to live only here), ONE reading of
# requires.txt (the PREREQS array used to live only here).
. "$SRC/lib/edy-rdp-env.sh"
. "$SRC/lib/edy-rdp-requires.sh"

VERSION="$( [[ -f "$SRC/VERSION" ]] && cat "$SRC/VERSION" || echo "1.1.1" )"
ROOT="/opt/$PROJECT"
ACTION=deploy
KEEP=1
WITH_SELKIES=0; SELKIES_PKG=""; WITH_WEBRTC=0
WITH_USERS=0; WITH_DEPS=0; WITH_IMAGE=0; WITH_UNITS=0; WITH_ALRD=0; ALRD_USER=""
WHEELS=""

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

say()  { printf '  %-12s %s\n' "$1" "$2"; }
ok()   { printf '  ok   %s\n' "$*"; }
warn() { printf '  WARN %s\n' "$*" >&2; }
die()  { printf 'FATAL %s\n' "$*" >&2; exit 1; }

while (($#)); do
  case "$1" in
    --install-to) ROOT="${2:-}"; shift 2 ;;
    --wheels)     WHEELS="${2:?--wheels needs a directory}"; shift 2 ;;
    --with-users) WITH_USERS=1; shift ;;
    --with-deps)  WITH_DEPS=1; shift ;;
    --with-image) WITH_IMAGE=1; shift ;;
    --with-units) WITH_UNITS=1; shift ;;
    --with-selkies) WITH_SELKIES=1; shift ;;
    --with-webrtc) WITH_WEBRTC=1; shift ;;
    --selkies-pkg) SELKIES_PKG="${2:?--selkies-pkg needs a file}"; shift 2 ;;
    --with-locked-remote-desktop) WITH_ALRD=1; shift ;;   # opt-in, NOT in --all (security tradeoff)
    --alrd-user)  ALRD_USER="${2:?--alrd-user needs a name}"; shift 2 ;;   # desktop user for the above
    --all)        WITH_USERS=1; WITH_DEPS=1; WITH_IMAGE=1; WITH_UNITS=1; shift ;;
    --verify)     ACTION=verify; shift ;;
    --uninstall)  ACTION=uninstall; shift ;;
    --remove)     ACTION=remove; shift ;;
    -h|--help)    sed -n '2,40p' "$SELF" | sed 's/^# \?//'; exit 0 ;;
    *)            die "unknown option: $1" ;;
  esac
done
[[ "$ROOT" == /* ]] || die "--install-to must be an absolute path (got: $ROOT)"
[[ -z "$SELKIES_PKG" || "$SELKIES_PKG" == /* ]] || die "--selkies-pkg must be an absolute path (got: $SELKIES_PKG)"
[[ -z "$WHEELS" || "$WHEELS" == /* ]] || die "--wheels must be an absolute path (got: $WHEELS)"

# The outcome, unmistakably. A job wrapper once masked this script's exit
# status and a deploy that had died half-way read as done (the Sep-18 deploy
# swapped the payload alias and never linked it). The last line is now either
# "DEPLOY OK <version>" or "DEPLOY FAILED (<step>)", whatever the wrapper does
# with the status; the EXIT trap covers die, set -e and a failing command alike.
STEP=start
step() { STEP=$1; printf '\n%s\n' "$1"; }
trap 'rc=$?; if (( rc != 0 )); then printf "\nDEPLOY FAILED (%s) rc=%d\n" "$STEP" "$rc" >&2; fi' EXIT

D="${DESTDIR:-}"
ROOT_D="$D$ROOT"
NEW="$ROOT_D/payload-$VERSION"
ENVF="$ROOT_D/.env"
LEGACY_DEFAULT="$D/etc/default/edy-rdp"

[[ $EUID -eq 0 || -n "$D" ]] || die "run as root, through the job runner
(/srv/jobs, submit-job.sh). Nothing was changed."

OWN=()
[[ $EUID -eq 0 && -z "$D" ]] && OWN=(-o root -g root)

remove_old_payload() {
    local p=$1 real root_real
    [[ -d "$p" && ! -L "$p" ]]  || die "refusing: $p is not a real directory"
    real="$(readlink -f -- "$p")"           || die "refusing: cannot resolve $p"
    root_real="$(readlink -f -- "$ROOT_D")" || die "refusing: cannot resolve $ROOT_D"
    [[ "$real" == "$root_real"/payload-* ]] \
        || die "refusing to recursively remove $real - not a payload dir under $root_real"
    [[ "$real" != "$root_real" ]] || die "refusing: that is the install root"
    rm -rf -- "$real"; say removed "$real"
}

# ---------------------------------------------------------------------------
# OS prerequisites (--with-deps), from requires.txt through lib/edy-rdp-requires.sh:
# the names, the minimum versions, the probes and the distro package mapping all
# live there, shared with install.sh (check 8b) and the relay's bootstrap. This
# file no longer carries a list of its own to disagree with. A re-run installs
# nothing that is present at or above its minimum.
# ---------------------------------------------------------------------------
MISSING_PREREQS=()

report_prereqs() {   # always runs; only --with-deps installs
    req_load "$SRC/$REQUIRES" || die "cannot parse $SRC/$REQUIRES"
    if req_check; then
        ok "prerequisites: all ${#REQ_NAMES[@]} present at or above minimum (FreeRDP3 client: $(req_freerdp_bin))"
        return 0
    fi
    MISSING_PREREQS=("${REQ_MISSING[@]}" "${REQ_OUTDATED[@]}")
    printf '%s\n' "  prerequisites MISSING or below minimum: ${MISSING_PREREQS[*]}"
    return 1
}

install_deps() {
    local cmd tx_before tx_after tx_before_ok=0 tx_after_ok=0
    report_prereqs && return 0
    cmd="$(req_fix_command "${MISSING_PREREQS[@]}")"
    [[ "$cmd" != "install manually"* ]] || die "no supported package manager found; $cmd
    (see docs/COMPATIBILITY.md)"
    # Bracketed as tightly as possible around the one command that can actually
    # create a new dnf/yum transaction, so the dependency-snapshot "after" call
    # (run_depsnapshot(), below) attributes a rollback candidate ONLY to what
    # THIS eval itself did -- not to anything else that runs later in this same
    # deploy (image pull, unit install, config steps), which comparing against
    # a snapshot taken at the very end of the whole run could otherwise
    # misattribute (KNOWN_ISSUES I64 F3). depsnapshot_current_tx() is
    # best-effort and never fails the deploy on its own -- but BOTH readings
    # must have genuinely succeeded before comparing them: depsnapshot_current_tx()
    # returns empty stdout for "no dnf/yum history yet" (a real answer) AND for
    # "the query itself failed" (unknown) alike, distinguished only by its own
    # exit status. Comparing on VALUE alone let a failed tx_before reading
    # (empty, indistinguishable from "no history") plus a successful tx_after
    # reading make an already-existing transaction look newly created by this
    # run (KNOWN_ISSUES I64 follow-up) -- require both exit codes to be 0.
    tx_before="$(depsnapshot_current_tx)" && tx_before_ok=1
    say installing "$cmd"
    eval "$cmd" || die "prerequisite install failed (docs/COMPATIBILITY.md has the
    per-distro notes)"
    tx_after="$(depsnapshot_current_tx)" && tx_after_ok=1
    if (( tx_before_ok && tx_after_ok )) && [[ -n "$tx_after" && "$tx_after" != "$tx_before" ]]; then
        DEPSNAPSHOT_INSTALL_TX="$tx_after"
    fi
    req_freerdp_bin >/dev/null 2>&1 || die "a FreeRDP >= 3 client is still absent.
    Debian 12 and RHEL 8 ship only FreeRDP 2, which lacks RDSTLS - the protocol
    grd's port 3390 handover requires. See docs/COMPATIBILITY.md."
    # The bridge launcher invokes 'xfreerdp3' by name; alias where it is 'xfreerdp'.
    if ! command -v xfreerdp3 >/dev/null 2>&1 && [[ "$(req_freerdp_bin)" == "xfreerdp" ]]; then
        ln -sf "$(command -v xfreerdp)" /usr/local/bin/xfreerdp3
        say aliased "xfreerdp3 -> $(command -v xfreerdp)"
    fi
}

# The migration: this project's relay group used to be named edy-rdp. A host
# deployed before the rename has real members in that group; a plain
# check-and-create here would leave THAT group alone and groupadd a brand-new,
# EMPTY $RELAY_GROUP, so the next unit restart picks up the new group and every
# existing edy-rdp member silently loses access. groupmod -n renames in place -
# same GID, same members, nothing dropped.
#
# Runs UNCONDITIONALLY in do_deploy(), NOT gated behind --with-users, same
# reasoning as migrate_legacy_env() above: renaming an EXISTING group to the
# name this version's units now reference is a compatibility carry-forward for
# a host that already opted in once, not a new grant of capability. install.sh's
# own preflight (check 8) requires $RELAY_GROUP to exist UNCONDITIONALLY,
# regardless of --with-users - it always has, on the assumption that a fresh
# host ran --with-users exactly once at initial setup and every plain redeploy
# since has relied on the group already being there. Gating the rename itself
# behind --with-users broke that assumption for every host deployed before this
# rename (this project's own edt1 included): a plain, no-flags redeploy - the
# pattern used for every routine update this project makes, and the ONLY one
# self-update's own deploy.sh invocation ever uses - would otherwise hit
# install.sh's fatal group-missing check on every such host until an operator
# remembered to pass --with-users first. A brand-new host where NEITHER name
# exists is untouched here (return 0) and still needs --with-users on its
# first-ever deploy, exactly as it always has - only the RENAME of an existing
# group is unconditional, not the creation of a new one.
migrate_group_rename() {
    # A staged/DESTDIR deploy (the test suite's own roundtrip tests, run on a
    # real developer/CI host that may itself have a genuine "edy-rdp" group)
    # exercises the file-copying/rendering logic only and must NEVER touch the
    # actual host's real system accounts -- unlike create_users(), which is
    # implicitly protected because no test ever passes --with-users, this
    # function is unconditional and needs its OWN explicit guard, the same one
    # preflight's noexec check and the --with-units unit-enabling step already
    # use. Found by this project's own test suite: without this guard, running
    # the staged roundtrip test on a host that already has a real "edy-rdp"
    # group renamed THAT REAL GROUP.
    [[ -z "$D" ]] || return 0
    getent group "$RELAY_GROUP" >/dev/null && return 0
    getent group edy-rdp >/dev/null || return 0
    groupmod -n "$RELAY_GROUP" edy-rdp \
        || die "could not rename group edy-rdp -> $RELAY_GROUP. Fix by hand
    (groupmod -n $RELAY_GROUP edy-rdp) and re-run. Nothing else was changed."
    say renamed "group edy-rdp -> $RELAY_GROUP (GID and members preserved)"
}

# The shadow-group analogue: I50/1.8.0 shipped EDY_RDP_SHADOW_GROUP defaulting
# to "rdp-shadow", chosen before the rename above; this brings it in line with
# the same "cockpit-guac-rdp" convention. Two independent things, both
# unconditional (no --with-users gate, for the same reason migrate_group_rename
# above is unconditional - an already-deployed host must pick this up on its
# next plain redeploy) and both idempotent:
#
#   a. an existing "rdp-shadow" group is renamed in place (same GID, same
#      members) unless "cockpit-guac-rdp-shadow" already exists, in which case
#      there is nothing left to do.
#   b. this host's OWN .env, if it carries the old shipped default verbatim
#      (a full-line match, not a substring one), is rewritten to the new
#      default. That exact value can only have gotten into a deployed .env one
#      way - an earlier deploy's install.sh reconciliation auto-filling it from
#      .envdefault - so it must track the new default the same way (a) tracks
#      the group that default used to name. An operator who deliberately chose
#      some OTHER group name is never touched; an operator who happened to
#      deliberately choose "rdp-shadow" itself is pointed at the new default
#      too, which is safe either way (their group either already exists, and
#      (a) already left it alone, or it does not, and this simply matches them
#      to (a)'s target) - no extra logic is needed to tell the two apart.
migrate_shadow_group_rename() {
    # Same guard, same reason as migrate_group_rename() above: a staged/
    # DESTDIR test roundtrip must never rename a real host's actual group or
    # rewrite a real .env sitting outside the stage.
    [[ -z "$D" ]] || return 0

    if ! getent group cockpit-guac-rdp-shadow >/dev/null; then
        if getent group rdp-shadow >/dev/null; then
            groupmod -n cockpit-guac-rdp-shadow rdp-shadow \
                || die "could not rename group rdp-shadow -> cockpit-guac-rdp-shadow. Fix by hand
    (groupmod -n cockpit-guac-rdp-shadow rdp-shadow) and re-run. Nothing else was changed."
            say renamed "group rdp-shadow -> cockpit-guac-rdp-shadow (GID and members preserved)"
        fi
    fi

    if [[ -f "$ENVF" ]] && grep -qx 'EDY_RDP_SHADOW_GROUP=rdp-shadow' "$ENVF"; then
        sed -i 's/^EDY_RDP_SHADOW_GROUP=rdp-shadow$/EDY_RDP_SHADOW_GROUP=cockpit-guac-rdp-shadow/' "$ENVF"
        say updated "$ENVF: EDY_RDP_SHADOW_GROUP rdp-shadow -> cockpit-guac-rdp-shadow"
    fi
}

# I59: EDY_RDP_PULSE_SEAT_UID's and PULSE_SOURCE's shipped defaults change from a
# fixed uid/hand-typed sink name to "auto" (dynamic resolution of whichever seat
# is actually active, and its actual current default sink). Same idiom, same
# guard, as migrate_shadow_group_rename() above: unconditional (an already-
# deployed host must pick this up on its next plain redeploy, not just
# --with-users), each key rewritten only on an EXACT full-line match against the
# value that could only have gotten into a deployed .env by inheriting the OLD
# shipped default verbatim (install.sh's own .envdefault reconciliation) -- an
# operator who deliberately pinned a specific uid or sink name, even one that
# happens to equal 1000 or the old example string, is never distinguishable from
# "never customized" this way and is left alone either way it goes: pinned to
# THIS host's real value, migrating to "auto" would silently start following
# whoever else logs in instead, which is the one behavior change this migration
# must never make on its own.
migrate_pulse_auto_defaults() {
    [[ -z "$D" ]] || return 0
    [[ -f "$ENVF" ]] || return 0
    if grep -qx 'EDY_RDP_PULSE_SEAT_UID=1000' "$ENVF"; then
        sed -i 's/^EDY_RDP_PULSE_SEAT_UID=1000$/EDY_RDP_PULSE_SEAT_UID=auto/' "$ENVF"
        say updated "$ENVF: EDY_RDP_PULSE_SEAT_UID 1000 -> auto (follows whichever seat is active)"
        # A prior --with-units on THIS host, before this migration, enabled the
        # OLD per-uid pair for exactly the uid just migrated away from (1000) -
        # found by adversarial review: left running, it would keep re-binding
        # uid 1000's own socket/sink over whatever the new -auto pair resolves
        # every time uid 1000's own session changes, silently reintroducing the
        # "wrong uid recorded" bug this migration exists to fix, on precisely
        # the uid it used to be pinned to. Safe unconditionally: disabling/
        # stopping a unit that was never enabled is a harmless no-op.
        systemctl disable --now edy-rdp-pulse-seat@1000.path 2>/dev/null \
            && say disabled "edy-rdp-pulse-seat@1000.path (superseded by edy-rdp-pulse-seat-auto.path)"
        systemctl stop edy-rdp-pulse-rebind@1000.service 2>/dev/null || true
    fi
    if grep -qx 'PULSE_SOURCE=alsa_output.pci-0000_01_00.1.hdmi-stereo.monitor' "$ENVF"; then
        sed -i 's/^PULSE_SOURCE=alsa_output.pci-0000_01_00.1.hdmi-stereo.monitor$/PULSE_SOURCE=auto/' "$ENVF"
        say updated "$ENVF: PULSE_SOURCE <old default example> -> auto (re-resolves the active seat's own default sink)"
    fi
}

create_users() {
    getent group "$RELAY_GROUP" >/dev/null \
        || { groupadd --system "$RELAY_GROUP"; say created "group $RELAY_GROUP"; }
    getent passwd "$RELAY_USER" >/dev/null \
        || { useradd --system --no-create-home --shell /usr/sbin/nologin \
                     -g "$RELAY_GROUP" "$RELAY_USER"; say created "user $RELAY_USER"; }
    ok "$RELAY_USER:$RELAY_GROUP present (uid $(id -u "$RELAY_USER"))"
}

# ---------------------------------------------------------------------------
# Dependency tracking (KNOWN_ISSUES I64): a snapshot of this host's full
# package inventory, plus a bounded dependency graph for the requires.txt
# tracked set, taken TWICE per deploy.sh run -- once right after the payload
# swap (the "before" picture: what this host had BEFORE anything below this
# point touches it) and once at the very end (the "after" picture, including
# whatever --with-deps/--with-units just did). Both run UNCONDITIONALLY, on
# every deploy.sh invocation, not just --with-deps ones: a plain deploy
# showing "nothing changed" is itself a useful, correct data point.
#
# Runs the NEWLY-INSTALLED payload's OWN copy of the script (never this
# checkout's), the same "run the installed copy, not the checkout" principle
# do_deploy() already applies to install.sh. ALWAYS best-effort: a snapshot
# failure must never fail an actual deployment (this is diagnostic tooling,
# not load-bearing) -- warn and continue, matching pull_image()'s own graceful
# degradation on a pull failure.
# ---------------------------------------------------------------------------
# DEPSNAPSHOT_INSTALL_TX carries the exact dnf/yum transaction id
# install_deps() itself was observed to create (see its own tx_before/tx_after
# bracket) forward to the matching "after" call, within THIS SAME deploy.sh
# process only (never persisted, never read from anywhere else). Deliberately
# NOT derived from comparing two full snapshots' own transaction readings --
# see attributable_transaction_id() in depcheck/edy-rdp-depsnapshot.py for why
# that was imprecise (KNOWN_ISSUES I64 F3) and depsnapshot_current_tx() below.
DEPSNAPSHOT_INSTALL_TX=""

# A cheap, standalone read of this host's current dnf/yum transaction id (pm
# detection + one history query, no inventory scan) -- used only to bracket
# install_deps()'s own package-manager invocation. Best-effort like every
# other depsnapshot call here: never fails the deploy on its own.
# Exit 0 with the current dnf/yum transaction id on stdout (possibly empty,
# meaning "no history yet" -- a real answer) ONLY when the query genuinely
# completed; exit 1 with nothing on stdout otherwise (script missing, or
# edy-rdp-depsnapshot.py's own current-tx exited non-zero because the
# underlying query itself failed). install_deps() MUST check this exit
# status, not just the printed value -- see its own comment for why
# conflating "failed" with "no history" is unsafe.
depsnapshot_current_tx() {
    local script="$ROOT_D/payload/depcheck/edy-rdp-depsnapshot.py" out
    [[ -x "$script" ]] || return 1
    out="$(PYTHONPATH="$ROOT_D/payload/relay" "$script" current-tx 2>/dev/null)" || return 1
    sed -n 's/^CURRENT_TX=//p' <<<"$out" | tail -n1
}

run_depsnapshot() {
    local label=$1 script="$ROOT_D/payload/depcheck/edy-rdp-depsnapshot.py" out rc=0
    local -a extra_args=()
    if [[ ! -x "$script" ]]; then
        warn "dependency snapshot ($label) skipped: $script missing or not executable"
        return 0
    fi
    if [[ "$label" == after && -n "$DEPSNAPSHOT_INSTALL_TX" ]]; then
        extra_args=(--install-tx "$DEPSNAPSHOT_INSTALL_TX")
    fi
    # depcheck/edy-rdp-depsnapshot.py imports its sibling module (relay/depcheck.py)
    # the same sys.path.insert(dirname(__file__)) idiom relay/edy_rdp_reaper.py
    # already uses to import relay/session_registry.py, which only resolves
    # once install.sh has linked both into the SAME flattened $LIBEXECDIR.
    # The "before" snapshot runs before install.sh
    # (see this function's callers), so PYTHONPATH points straight at the
    # payload's own relay/ directory instead of relying on that flattening.
    out="$(PYTHONPATH="$ROOT_D/payload/relay" "$script" snapshot --root "$ROOT_D" \
                              --requires "$ROOT_D/payload/$REQUIRES" \
                              --deploy-version "$VERSION" --label "$label" \
                              "${extra_args[@]}" 2>&1)" || rc=$?
    if (( rc == 0 )); then
        say snapshot "dependency snapshot ($label) recorded"
    else
        warn "dependency snapshot ($label) failed (non-fatal, diagnostic only -- see
       docs/KNOWN_ISSUES.md I64):
$(sed 's/^/    /' <<<"$out")"
    fi
    return 0
}

# Guarantees the console shadow-gate's group exists under --with-users, the
# reversal of I50/1.8.0's original "an operator's own, deliberate step"
# decision (docs/KNOWN_ISSUES.md) - now mirroring how that same flag already
# guarantees RELAY_GROUP/RELAY_USER. Called from do_deploy() AFTER the
# installed install.sh runs, not beside create_users() above: create_users()
# has to run BEFORE install.sh because install.sh's own preflight (check 8)
# requires RELAY_GROUP/RELAY_USER to already exist, but .env has not been
# placed or reconciled yet at that point - install.sh is what does that.
# EDY_RDP_SHADOW_GROUP carries no such preflight requirement (lib/edy-rdp-
# env.sh's validation deliberately has no getent-existence check for it), so
# nothing forces this earlier, and reading $ENVF before install.sh has
# reconciled it would guess at the wrong value for a host that customizes it.
ensure_shadow_group() {
    local g
    g="$(env_get "$ENVF" EDY_RDP_SHADOW_GROUP 2>/dev/null || true)"
    [[ -n "$g" ]] || return 0   # blanked = the gate is off; nothing to guarantee
    getent group "$g" >/dev/null \
        || { groupadd --system "$g"; say created "group $g"; }
}

# ---------------------------------------------------------------------------
# Selkies (--with-selkies): the optional streaming engine. ONE pinned release, ONE hard-coded
# SHA-256 per package file, verified before anything is installed. Values are the release's own
# asset digests (GitHub API, selkies-project/selkies tag 2.3.0) and were re-computed from the
# downloaded .deb. Bumping the pin means: new version + new hashes here, SELKIES_VERSION in
# selkies/edy_rdp_selkies_broker.py (PINNED_VERSION), and a refreshed selkies-web/ client
# (selkies/edy-rdp-selkies-client-refresh.py) -- the broker refuses a client/server mismatch.
# No pip: the package carries its own interpreter-free executable.
# ---------------------------------------------------------------------------
# upstream-patch: selkies/0025
SELKIES_VERSION=2.3.0
SELKIES_URL_BASE="https://github.com/selkies-project/selkies/releases/download/$SELKIES_VERSION"
declare -A SELKIES_SHA256=(
    [selkies-2.3.0-amd64.deb]=a382ebe860d14fb2b1adf42d1c1ecb9eb55f17b19d1acd21d01cf987cb796114
    [selkies-2.3.0-arm64.deb]=e8690529b98371b959707dfee3a47644d55afa996a30fcc8bed798d46b4eca1b
    [selkies-2.3.0-x86_64.rpm]=ce88333a43ac65aa01b086a23f2b9013f2d59bb09d5ba35edb1598942d5f6eb8
    [selkies-2.3.0-aarch64.rpm]=1f461216f5e920bce80e3aa86ccefa9806198528044bdc5c5652ad2f006cee48
)
SELKIES_BIN=/opt/selkies/bin/selkies

selkies_pkg_name() {
    local m; m="$(uname -m)"
    if command -v dpkg >/dev/null 2>&1; then
        case "$m" in x86_64) echo "selkies-$SELKIES_VERSION-amd64.deb" ;; aarch64) echo "selkies-$SELKIES_VERSION-arm64.deb" ;; *) return 1 ;; esac
    elif command -v rpm >/dev/null 2>&1; then
        case "$m" in x86_64|aarch64) echo "selkies-$SELKIES_VERSION-$m.rpm" ;; *) return 1 ;; esac
    else
        return 1
    fi
}

# selkies_verify FILE EXPECTED-NAME - refuse unless the file's SHA-256 is the pinned one for that name.
selkies_verify() {
    local file=$1 name=$2 want got
    want="${SELKIES_SHA256[$name]:-}"
    [[ -n "$want" ]] || die "no pinned SHA-256 for $name"
    got="$(sha256sum -- "$file" | awk '{print $1}')"
    [[ "$got" == "$want" ]] || die "SHA-256 MISMATCH for $name: expected $want, got $got. Refusing to install; nothing was changed."
    ok "SHA-256 verified: $name"
}

# The per-session password file is protected by a POSIX ACL for one uid (setfacl), not by a group.
ensure_acl_tools() {
    command -v setfacl >/dev/null 2>&1 && return 0
    [[ -z "$D" ]] || { say staged "setfacl check skipped under DESTDIR"; return 0; }
    say installing "the acl package (setfacl: per-uid ACL on the Selkies password file)"
    if   command -v apt-get >/dev/null 2>&1; then DEBIAN_FRONTEND=noninteractive apt-get install -y acl >/dev/null
    elif command -v dnf     >/dev/null 2>&1; then dnf install -y acl >/dev/null
    elif command -v zypper  >/dev/null 2>&1; then zypper -n install acl >/dev/null
    elif command -v pacman  >/dev/null 2>&1; then pacman -S --noconfirm acl >/dev/null
    fi
    command -v setfacl >/dev/null 2>&1 || die "setfacl is required for --with-selkies (install the 'acl' package)"
}

install_selkies() {
    local have name tmp pkg
    have="$("$SELKIES_BIN" --version 2>/dev/null | sed -n 's/^selkies \([0-9][0-9.]*\).*/\1/p' | head -n1 || true)"
    if [[ "$have" == "$SELKIES_VERSION" ]]; then ok "Selkies $have already installed"; return 0; fi
    [[ -z "$D" ]] || { say staged "Selkies install skipped under DESTDIR"; return 0; }
    name="$(selkies_pkg_name)" || die "no pinned Selkies package for this host (needs dpkg or rpm, x86_64 or aarch64)"
    tmp="$(mktemp -d)"; chmod 0700 "$tmp"
    pkg="$tmp/$name"
    if [[ -n "$SELKIES_PKG" ]]; then
        [[ -f "$SELKIES_PKG" ]] || die "--selkies-pkg $SELKIES_PKG is not a file"
        install -m 0600 -- "$SELKIES_PKG" "$pkg"
    else
        command -v curl >/dev/null 2>&1 || die "curl is needed to fetch Selkies (or pass --selkies-pkg FILE)"
        say fetching "$SELKIES_URL_BASE/$name"
        curl --proto '=https' --tlsv1.2 -fsSL --retry 3 -o "$pkg" "$SELKIES_URL_BASE/$name" \
            || { rm -rf -- "$tmp"; die "could not download $name"; }
    fi
    selkies_verify "$pkg" "$name" || { rm -rf -- "$tmp"; exit 1; }
    case "$name" in
        *.deb) DEBIAN_FRONTEND=noninteractive apt-get install -y --allow-downgrades "$pkg" >/dev/null ;;
        *.rpm) if command -v dnf >/dev/null 2>&1; then dnf install -y "$pkg" >/dev/null; else rpm -Uvh --replacepkgs "$pkg" >/dev/null; fi ;;
    esac || { rm -rf -- "$tmp"; die "installing $name failed"; }
    rm -rf -- "$tmp"
    have="$("$SELKIES_BIN" --version 2>/dev/null | sed -n 's/^selkies \([0-9][0-9.]*\).*/\1/p' | head -n1 || true)"
    [[ "$have" == "$SELKIES_VERSION" ]] || die "Selkies installed but reports version '$have', not $SELKIES_VERSION"
    ok "Selkies $have installed ($SELKIES_BIN)"
}

enable_selkies() {
    [[ -z "$D" ]] || return 0
    systemctl daemon-reload
    getent group "$RELAY_GROUP" >/dev/null \
        || warn "group $RELAY_GROUP does not exist: edy-rdp-selkies.socket cannot start until it does (--with-users)"
    systemctl enable --now edy-rdp-selkies.socket \
        || die "could not start edy-rdp-selkies.socket (journalctl -u edy-rdp-selkies.socket)"
    say enabled "edy-rdp-selkies.socket (Selkies broker)"
    # 1.12.x ran each desktop as a SYSTEM unit edy-rdp-selkies@<uid>.service (private bus). install.sh removed the
    # template; stop the instances still running from it (their users' pages reconnect and get a user-manager desktop).
    systemctl stop 'edy-rdp-selkies@*' 2>/dev/null || true
    # a broker already running keeps the OLD code until restarted; it holds only keys, which are re-issued
    systemctl try-restart edy-rdp-selkies-broker.service || true
}

# --with-webrtc's settings, checked in pre-flight with the forwarder's OWN parsers (what it would refuse to start on stops the deploy while
# nothing has been changed). $1 = the .env this host has now, or empty when it has none yet. Prints the problem and returns 1.
webrtc_env_problem() {
    local addrs="" nets=""
    if [[ -n "$1" ]]; then
        addrs="$(env_get "$1" EDY_RDP_WEBRTC_LISTEN_ADDRS || true)"
        nets="$(env_get "$1" EDY_RDP_WEBRTC_CLIENT_NETS || true)"
    fi
    if [[ -z "${addrs//[ ,]/}" ]]; then
        echo "--with-webrtc needs EDY_RDP_WEBRTC_LISTEN_ADDRS in $ENVF (the addresses of THIS host that clients open Cockpit on, e.g. 192.168.2.14,172.16.0.1)."
        return 1
    fi
    python3 -I -B - "$SRC/webrtc" "$addrs" "$nets" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
import edy_rdp_webrtc as W
if not W.parse_addrs(sys.argv[2]):
    print("EDY_RDP_WEBRTC_LISTEN_ADDRS: a comma-separated list of this host's own IPv4 addresses (not loopback, link-local, multicast or %s)" % W.INTERNAL_ADDR)
    sys.exit(1)
if not W.parse_nets(sys.argv[3] or W.DEFAULT_CLIENT_NETS):
    print("EDY_RDP_WEBRTC_CLIENT_NETS: a comma-separated list of private or 100.64.0.0/10 IPv4 networks")
    sys.exit(1)
PY
}

# --with-webrtc: the opt-in WebRTC transport. The units were PLACED by install.sh; this is the only thing that enables them. It refuses
# without a listen-address list (a forwarder that listens nowhere is useless and an empty nft set closes the whole range, which is
# harmless but not what anyone asked for). Order: the interface + nft guard first, then the forwarder.
enable_webrtc() {
    [[ -z "$D" ]] || return 0
    local addrs
    # A failure here RETURNS (never dies): the payload is already swapped in, so the rest of the deploy (the firewall refresh above all) must still
    # run. do_deploy reports the failure at the end. The settings themselves were checked in pre-flight (webrtc_env_problem).
    addrs="$(env_get "$ENVF" EDY_RDP_WEBRTC_LISTEN_ADDRS || true)"
    [[ -n "$addrs" ]] || { warn "EDY_RDP_WEBRTC_LISTEN_ADDRS in $ENVF is empty"; return 1; }
    # the forwarder's static account: the nft guard names its uid (a DynamicUser's changes at every start)
    getent passwd edy-rdp-webrtc >/dev/null 2>&1 \
        || useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin --user-group edy-rdp-webrtc \
        || { warn "could not create the system account edy-rdp-webrtc"; return 1; }
    systemctl daemon-reload || { warn "systemctl daemon-reload failed"; return 1; }
    systemctl enable edy-rdp-webrtc-net.service edy-rdp-webrtc-fwd.service \
        || { warn "could not enable the WebRTC units"; return 1; }
    systemctl reload-or-restart edy-rdp-webrtc-net.service \
        || { warn "could not start edy-rdp-webrtc-net.service (journalctl -u edy-rdp-webrtc-net.service)"; return 1; }
    systemctl restart edy-rdp-webrtc-fwd.service \
        || { warn "could not start edy-rdp-webrtc-fwd.service (journalctl -u edy-rdp-webrtc-fwd.service)"; return 1; }
    say enabled "edy-rdp-webrtc-net.service, edy-rdp-webrtc-fwd.service (WebRTC transport; listen $addrs)"
}

# A plain deploy re-applies an ALREADY ACTIVE WebRTC guard (a changed rule or address list is enforced at once, atomically) and nothing else:
# a host that never enabled the transport is left exactly as it was, and an active forwarder is not restarted (its registrations are in memory).
refresh_active_webrtc() {
    [[ -z "$D" ]] || return 0
    if systemctl is-active -q edy-rdp-webrtc-net.service 2>/dev/null; then
        systemctl daemon-reload || true
        systemctl reload edy-rdp-webrtc-net.service \
            && say reloaded "edy-rdp-webrtc-net.service (atomic nft replace)" \
            || warn "systemctl reload edy-rdp-webrtc-net.service failed - the OLD guard may still be loaded"
    fi
    return 0
}

pull_image() {
    local img
    img="$(env_get "$ENVF" GUACD_IMAGE || true)"
    [[ -n "$img" ]] || die "GUACD_IMAGE is not set in $ENVF"
    command -v podman >/dev/null 2>&1 || die "podman is not installed (--with-deps)"
    say pulling "$img"
    podman pull "$img" >/dev/null && ok "guacd image ready: $img" \
        || warn "could not pull $img; edy-rdp-guacd.service will pull it on first start"
}

# ---------------------------------------------------------------------------
copy_declared_payload_into() {
    local dst=$1 f d
    install -d -m 0755 "${OWN[@]}" -- "$dst"
    for f in "${PAGE[@]}"; do install -m 0644 "${OWN[@]}" -- "$SRC/$f" "$dst/$f"; done
    for f in "${PAGE_DIRS[@]}"; do
        install -d -m 0755 -- "$dst/$f"
        find "$SRC/$f" -maxdepth 1 -type f -exec install -m 0644 -- {} "$dst/$f/" \;
    done
    for f in "${PAYLOAD_DIRS[@]}"; do      # read by the broker and the shim helper beside selkies/ (docs/SHIMS.md); not served
        install -d -m 0755 -- "$dst/$f"
        find "$SRC/$f" -maxdepth 1 -type f -exec install -m 0644 -- {} "$dst/$f/" \;
    done
    for f in "${PAGE_PKGS[@]}"; do      # a whole tree (assets/ subdirectory included)
        d="${f%%:*}"
        while IFS= read -r -d '' g; do
            install -D -m 0644 "${OWN[@]}" -- "$SRC/$g" "$dst/$g"
        done < <(cd -- "$SRC" && find "$d" -type f -print0)
    done
    for f in "${LIBEXEC[@]}"; do
        d="$dst/$(dirname -- "${f%%:*}")"
        install -d -m 0755 -- "$d"
        install -m 0755 "${OWN[@]}" -- "$SRC/${f%%:*}" "$dst/${f%%:*}"
    done
    # libs are sourced, never executed: 0644, and install.sh links them beside
    # the scripts under $LIBEXECDIR
    for f in "${LIBS[@]}"; do
        d="$dst/$(dirname -- "${f%%:*}")"
        install -d -m 0755 -- "$d"
        install -m 0644 "${OWN[@]}" -- "$SRC/${f%%:*}" "$dst/${f%%:*}"
    done
    install -d -m 0755 -- "$dst/systemd" "$dst/hardening"
    for f in "${UNITS[@]}"; do
        [[ -f "$SRC/systemd/$f.in" ]] && install -m 0644 -- "$SRC/systemd/$f.in" "$dst/systemd/$f.in"
        [[ -f "$SRC/systemd/$f"    ]] && install -m 0644 -- "$SRC/systemd/$f"    "$dst/systemd/$f"
    done
    for f in "${SYSFILES[@]}"; do
        d="$dst/$(dirname -- "${f%%:*}")"
        install -d -m 0755 -- "$d"
        install -m 0644 "${OWN[@]}" -- "$SRC/${f%%:*}" "$dst/${f%%:*}"
    done
    install -m 0644 "${OWN[@]}" -- "$SRC/$ENVDEFAULT" "$dst/$ENVDEFAULT"
    # requires.txt SHIPS now: the bootstrap verifies the host against it at every
    # relay start. requirements.txt ships with it; when it names anything, the
    # wheels the bootstrap installs OFFLINE ride along under wheels/ - a service
    # start must never reach an index, so the fetch happens HERE, once, on a host
    # with access (or comes pre-fetched via --wheels on one without).
    install -m 0644 "${OWN[@]}" -- "$SRC/$REQUIRES"     "$dst/$REQUIRES"
    install -m 0644 "${OWN[@]}" -- "$SRC/$REQUIREMENTS" "$dst/$REQUIREMENTS"
    if (( $(req_pip_count "$SRC/$REQUIREMENTS") > 0 )); then
        install -d -m 0755 -- "$dst/wheels"
        if [[ -n "$WHEELS" ]]; then
            local nw=0
            for f in "$WHEELS"/*.whl; do
                [[ -f "$f" ]] || continue
                install -m 0644 "${OWN[@]}" -- "$f" "$dst/wheels/"; nw=$((nw+1))
            done
            (( nw > 0 )) || die "--wheels $WHEELS holds no .whl file"
            say vendored "$nw wheel(s) from $WHEELS"
        else
            python3 -m pip download -q -d "$dst/wheels" -r "$SRC/$REQUIREMENTS" \
                || die "pip download failed. A host without index access needs the wheels supplied:
    ./deploy.sh --wheels <dir of .whl built with 'pip download -d <dir> -r requirements.txt' on a connected host>"
            say vendored "wheels for $REQUIREMENTS into $dst/wheels (pip download)"
        fi
    fi
    install -m 0755 "${OWN[@]}" -- "$SRC/install.sh"  "$dst/install.sh"
    printf '%s\n' "$VERSION" > "$dst/VERSION"; chmod 0644 "$dst/VERSION"
    [[ -f "$SRC/LICENSE" ]] && install -m 0644 -- "$SRC/LICENSE" "$dst/LICENSE"
    # Opt-in "Allow Locked Remote Desktop" bundle + its enabler, so a deployed host
    # can run --with-locked-remote-desktop. Third-party (GPL, see extensions/*/COPYING).
    if [[ -d "$SRC/extensions/allowlockedremotedesktop@kamens.us" ]]; then
        install -d -m 0755 -- "$dst/extensions/allowlockedremotedesktop@kamens.us"
        install -m 0755 "${OWN[@]}" -- "$SRC/extensions/enable-locked-remote-desktop.sh" "$dst/extensions/enable-locked-remote-desktop.sh"
        find "$SRC/extensions/allowlockedremotedesktop@kamens.us" -maxdepth 1 -type f \
             -exec install -m 0644 -- {} "$dst/extensions/allowlockedremotedesktop@kamens.us/" \;
    fi
    # NOT shipped: .git/, docs/, img/, upstream/, scripts/, pod/, relay/test_*.py, tests/,
    # run_tests.sh, deploy.sh itself, CHANGELOG.md, README.md, any .env.
    # README.md in particular must not ship: it quotes the development root, and
    # `grep -rl <dev root> /opt/cockpit-guac-rdp` has to return nothing for the
    # one audit that catches a payload reaching back into a checkout.
    # relay/test_*.py are excluded by LIBEXEC naming them one by one, not by glob.
    return 0
}

# The migration: /etc/default/edy-rdp used to be this project's settings file.
# It is now [install path]/.env, because it was `.envdefault` wearing the wrong
# hat (DEPLOY-CONTRACT section 5: behaviour is .envdefault, content is
# etcdefaults/). An operator's edits move ACROSS; nothing is deleted here.
#
# ONLY the migration remains. Placing a missing .env from .envdefault, adding the
# keys a new version ships to a present one, and validating the result are
# install.sh's place_env now (it runs next, from the installed payload): the
# byte-copy this function used to do could not add a key to an operator's file,
# so an upgrade that added one died in install.sh's check 7 until somebody
# edited by hand - the Sep-18 deploy. The keys a legacy file lacks are appended
# by that same reconcile, so nothing here has to warn about them.
migrate_legacy_env() {
    if [[ -e "$ENVF" ]]; then
        say kept "$ENVF (install.sh places or reconciles it next)"
    elif [[ -f "$LEGACY_DEFAULT" ]]; then
        install -m 0644 "${OWN[@]}" -- "$LEGACY_DEFAULT" "$ENVF"
        say migrated "$LEGACY_DEFAULT -> $ENVF (your edits, carried across)"
        warn "$LEGACY_DEFAULT is left in place and is NO LONGER READ. Nothing here
       deletes your file - but two config files where one is ignored is how a
       setting gets changed and never takes effect. Remove it once you agree."
    fi
}

refresh_active_firewall() {
    [[ -z "$D" ]] || return 0
    if systemctl is-active -q edy-rdp-firewall.service 2>/dev/null; then
        step "refreshing the active firewall unit (rules + reserved ports, I61)"
        # the unit file itself may have just changed (1.10.7 added ExecReload=)
        systemctl daemon-reload || true
        systemctl reload-or-restart edy-rdp-firewall.service \
            && say reloaded "edy-rdp-firewall.service (atomic nft replace; reserved ports re-applied)" \
            || warn "systemctl reload edy-rdp-firewall.service failed - the OLD rules may still be
       loaded. Check: journalctl -u edy-rdp-firewall.service; nft list table inet edy_rdp_headless"
    fi
    return 0
}

preflight() {
    printf 'deploy pre-flight\n'
    [[ -f "$SRC/install.sh" && -f "$SRC/$ENVDEFAULT" && -f "$SRC/$REQUIRES" && -f "$SRC/$REQUIREMENTS" ]] \
        || die "install.sh, $ENVDEFAULT, $REQUIRES or $REQUIREMENTS is missing"
    if [[ -z "$D" ]]; then
        local mp; mp="$(df -P "$(dirname -- "$ROOT")" 2>/dev/null | awk 'NR==2{print $6}')"
        if [[ -n "$mp" ]] && findmnt -no OPTIONS --target "$mp" 2>/dev/null | tr ',' '\n' | grep -qx noexec; then
            die "the filesystem holding $ROOT ($mp) is mounted noexec. Every script
    under $LIBEXECDIR would fail at first click. Use --install-to, or remount."
        fi
    fi
    ok "install path $ROOT is usable"
    # The .env this host ALREADY has, vetted BEFORE anything is copied or the
    # alias swapped. install.sh's check 7 makes this same call - but it runs from
    # the INSTALLED payload, after the swap, and a refusal there is the Sep-18
    # half-deployed state all over again (alias new, links old; I43), only louder.
    # A stale or invalid operator value (a 1.3.x PULSE_SERVER, a LOUD log level)
    # must stop the deploy while the host is still exactly as it was. Required-
    # ness is not asked: reconcile appends the keys a new version adds. A legacy
    # /etc/default/edy-rdp about to be migrated is the same file one step earlier.
    local envf_now="" problems
    if   [[ -f "$ENVF" ]];           then envf_now="$ENVF"
    elif [[ -f "$LEGACY_DEFAULT" ]]; then envf_now="$LEGACY_DEFAULT"; fi
    if [[ -n "$envf_now" ]]; then
        # shellcheck disable=SC2086
        if problems="$(env_validate "$envf_now" "$SRC/$ENVDEFAULT" ${D:+--staged} --present-only)"; then
            ok "$envf_now validates (present keys)"
        else
            die "$envf_now would be refused by install.sh - stopping BEFORE anything is copied or swapped:
$(sed 's/^/    /' <<<"$problems")
    Fix the named key(s) and re-run. Nothing was changed."
        fi
    fi
    if ((WITH_WEBRTC)); then
        if problems="$(webrtc_env_problem "$envf_now")"; then
            ok "WebRTC settings validate (--with-webrtc)"
        else
            die "${problems:-the WebRTC settings could not be checked (python3)}
    Fix that and re-run. Nothing was changed."
        fi
    fi
    report_prereqs || warn "deploy will copy files, but the relay cannot run until these
       exist. Re-run with --with-deps, or install them yourself."
    ok "manifest: ${#PAGE[@]} page files, ${#LIBEXEC[@]} libexec, ${#LIBS[@]} libs, ${#UNITS[@]} units, ${#SYSFILES[@]} system files"
}

do_deploy() {
    STEP=pre-flight
    preflight
    step "deploy $PROJECT $VERSION -> $ROOT"
    install -d -m 0755 "${OWN[@]}" -- "$ROOT_D"

    rm -rf -- "$NEW.tmp"
    copy_declared_payload_into "$NEW.tmp"
    [[ -d "$NEW" ]] && remove_old_payload "$NEW"
    mv -T -- "$NEW.tmp" "$NEW"; say copied "$NEW"

    ln -sfn -- "payload-$VERSION" "$ROOT_D/payload.new"
    mv -T -- "$ROOT_D/payload.new" "$ROOT_D/payload"
    say swapped "$ROOT_D/payload -> payload-$VERSION"

    # BEFORE install_deps(): install_deps() is the one step in this whole
    # function that can actually invoke the package manager (--with-deps). A
    # "before" snapshot taken after it would already reflect whatever it just
    # installed/upgraded, defeating the entire point of a before/after diff.
    STEP="dependency snapshot (before)"
    run_depsnapshot before

    ((WITH_DEPS)) && { step "OS prerequisites"; install_deps; }

    step "configuration"
    migrate_legacy_env
    migrate_group_rename
    migrate_shadow_group_rename
    migrate_pulse_auto_defaults
    ((WITH_USERS)) && { step "users"; create_users; }

    # install.sh BEFORE the image pull: it places .env, and GUACD_IMAGE is read
    # from that file. (Users before install.sh: its check 8 wants them.)
    step "running the INSTALLED install.sh (not this checkout copy)"
    DESTDIR="$D" "$ROOT_D/payload/install.sh"

    # EVERY deploy creates the tmpfiles.d entries (install.sh has just copied the file): a plain `--with-selkies` deploy never reached the
    # --with-units block below, so a new /run/edy-rdp/... entry stayed missing until someone ran this by hand. Same `|| true` as there.
    [[ -z "$D" ]] && { systemd-tmpfiles --create /usr/lib/tmpfiles.d/edy-rdp.conf || true; }

    # AFTER install.sh, not beside create_users() above - see ensure_shadow_group()'s
    # own comment for why this one has to read the FINAL, reconciled .env.
    ((WITH_USERS)) && { step "shadow group"; ensure_shadow_group; }

    ((WITH_IMAGE)) && { step "guacd image"; pull_image; }

    if ((WITH_SELKIES)); then
        step "Selkies streaming (--with-selkies)"
        ensure_acl_tools
        install_selkies
        enable_selkies
    fi
    local webrtc_failed=0
    if ((WITH_WEBRTC)); then
        step "WebRTC transport (--with-webrtc)"
        enable_webrtc || webrtc_failed=1
    else
        refresh_active_webrtc
    fi

    # The one running-state change a plain deploy makes, and why (I61): install.sh
    # has just COPIED the nft rules and the reserved-ports sysctl drop-in, but the
    # kernel only reads them when edy-rdp-firewall.service starts or reloads. A
    # deploy without --with-units - which is what self-update runs - would
    # otherwise leave the new files on disk and the OLD rules in force until the
    # next reboot; that is how a stateless rule can outlive the release that
    # fixed it. Only a unit that is ALREADY active is touched (a host that never
    # enabled it stays as it was), and reload is an atomic nft replace: no
    # window, no session dropped.
    ((WITH_UNITS)) || refresh_active_firewall

    STEP="pruning old payloads"
    local p keepers
    # Newest by VERSION, not by spelling: plain sort -r ranks payload-1.9.3
    # above payload-1.10.10 (the '9' outsorts the '1'), so crossing a digit
    # boundary deleted the real rollback target and kept a stale one -- it did,
    # live on edt1, deploying 1.11.0.20261016 over 1.10.10.
    mapfile -t keepers < <(ls -1d "$ROOT_D"/payload-* 2>/dev/null | grep -v "payload-$VERSION\$" | sort -rV)
    for p in "${keepers[@]:$KEEP}"; do [[ -n "$p" ]] && remove_old_payload "$p"; done

    if ((WITH_UNITS)) && [[ -z "$D" ]]; then
        step "enabling units (--with-units)"
        # Order matters: the firewall table first, so 4822 is never briefly
        # world-reachable; then guacd; then the sockets that activate the relay.
        systemd-tmpfiles --create /usr/lib/tmpfiles.d/edy-rdp.conf || true
        systemctl daemon-reload
        dbus-send --system --type=method_call --dest=org.freedesktop.DBus \
            / org.freedesktop.DBus.ReloadConfig 2>/dev/null || true
        # enable, then reload-or-restart - NOT `enable --now`, which is a no-op on
        # this already-active oneshot and would leave an upgraded host enforcing
        # the OLD rules until reboot (I61). Inactive: this starts it.
        systemctl enable edy-rdp-firewall.service \
            && systemctl reload-or-restart edy-rdp-firewall.service \
            && say enabled "edy-rdp-firewall.service (rules + reserved ports applied)"
        systemctl enable --now edy-rdp-guacd.service    && say enabled edy-rdp-guacd.service
        systemctl enable --now edy-rdp-relay.socket edy-rdp-control.socket \
                               edy-rdp-reaper.timer && say enabled "relay+control sockets, reaper timer"
        systemctl start edy-rdp-relay.service || true
        # Audio: the path unit for the seat uid binds the pulse socket into the
        # shared dir at every login, so it reaches the running container (I42).
        # "auto" (I59, the default) means the active seat can be either uid (the
        # GDM greeter's, or a logged-in user's) and can change at any login/
        # logout, so it gets the non-templated -auto pair instead, which watches
        # for ANY login/logout and re-derives who is actually active each time,
        # rather than one path unit instance per fixed, known-in-advance uid.
        local uid
        uid="$(env_get "$ENVF" EDY_RDP_PULSE_SEAT_UID || echo auto)"
        if [[ "$uid" == auto ]]; then
            systemctl enable --now edy-rdp-pulse-seat-auto.path \
                && say enabled "edy-rdp-pulse-seat-auto.path (audio auto-follows the active seat: GDM greeter or a logged-in user)"
            # PathChanged= fires on the NEXT change under /run/user, never for a
            # login already in progress when the watch starts - this one explicit
            # run covers that (the script is idempotent either way), and also
            # restarts guacd once if this is the very first resolution (a fresh
            # PULSE_SOURCE cannot reach the container guacd.service just started
            # with --with-units above any other way - see edy-rdp-pulse-bind.sh).
            systemctl start edy-rdp-pulse-rebind-auto.service \
                && say bound "the active seat's pulse socket + PULSE_SOURCE, restarting guacd if either changed (edy-rdp-pulse-rebind-auto.service)" \
                || warn "edy-rdp-pulse-rebind-auto.service failed: journalctl -t edy-rdp-pulse-bind"
        else
            systemctl enable --now "edy-rdp-pulse-seat@${uid}.path" \
                && say enabled "edy-rdp-pulse-seat@${uid}.path (audio bind on seat login)"
            # PathChanged= fires on the NEXT change in the pulse directory, never for a
            # socket that already exists when the watch starts (and PathExists= would
            # busy-loop the path unit to death - see the unit). A seat logged in right
            # now is bound by this one explicit run; the script is idempotent.
            systemctl start "edy-rdp-pulse-rebind@${uid}.service" \
                && say bound "seat ${uid} pulse socket, if logged in (edy-rdp-pulse-rebind@${uid}.service)" \
                || warn "edy-rdp-pulse-rebind@${uid}.service failed: journalctl -t edy-rdp-pulse-bind"
        fi
        warn "edy-rdp-rotate-rdplogin.timer was NOT enabled. It rotates the 3390
       greeter door credential, which only matters once that door is configured
       at all (docs/KNOWN_ISSUES.md I29). Enable it deliberately:
           systemctl enable --now edy-rdp-rotate-rdplogin.timer"
    else
        printf '\nunits were rendered and placed, and NOT enabled%s.\n' "$( ((WITH_SELKIES)) && echo ' (except the Selkies broker socket, --with-selkies)')"
    fi

    if ((WITH_ALRD)); then
        step "locked-remote-desktop extension (--with-locked-remote-desktop)"
        # Opt-in and security-sensitive: it lets a remote RDP client unlock the
        # locked screen (and, mirroring the physical seat, the console itself).
        # Per-USER: the dconf write needs the target's live session. SUDO_USER is
        # empty on the /srv/jobs root path, so require an explicit --alrd-user there
        # rather than guessing (never target root).
        local au="${ALRD_USER:-${SUDO_USER:-}}"
        if [[ -z "$au" || "$au" == root ]]; then
            warn "skipped --with-locked-remote-desktop: no desktop user resolved (pass
       --alrd-user NAME, or run it yourself as that user, IN their session):
           $ROOT_D/payload/extensions/enable-locked-remote-desktop.sh"
        else
            "$ROOT_D/payload/extensions/enable-locked-remote-desktop.sh" --user "$au" \
                || warn "enable-locked-remote-desktop failed (run it in $au's graphical session)"
        fi
    fi

    STEP="dependency snapshot (after)"
    run_depsnapshot after

    if ((webrtc_failed)); then
        STEP="WebRTC transport (--with-webrtc)"
        die "the WebRTC transport was NOT fully enabled (see the WARN above). Everything else in this deploy was applied
    ($VERSION is installed). Fix the cause and re-run: $SELF --with-webrtc"
    fi

    cat <<EOF

deployed. This host no longer depends on the development share.

  bring it up:   sudo $SELF --with-units
  who may use it: usermod -aG $RELAY_GROUP <user>  (docs/GROUP-ACCESS-MODEL.md - who that
                 actually admits, and what console/remote/vnc need on top of it)
  verify:        ss -tlnp | grep 4822          (127.0.0.1 only)
                 nft list table inet edy_rdp_guacd
                 nft list table inet edy_rdp_headless    (ct state established,related first)
                 sysctl net.ipv4.ip_local_reserved_ports  (33000-33999)
                 ls -l /run/edy-rdp/guacd.sock
  rollback:      ln -sfn payload-<older> $ROOT/payload.new \\
                 && mv -T $ROOT/payload.new $ROOT/payload && $ROOT/payload/install.sh
  configure:     \$EDITOR $ENVF   then  systemctl restart edy-rdp-relay.service
  cockpit.socket was NOT touched.

DEPLOY OK $VERSION
EOF
}

do_verify() {
    STEP=verify
    printf 'deploy verify\n'
    local rc=0 problems p
    [[ -L "$ROOT_D/payload" ]] && ok "$ROOT_D/payload -> $(readlink -- "$ROOT_D/payload")" \
                               || { echo "  FAIL $ROOT_D/payload is not a symlink"; printf 'DEPLOY VERIFY FAILED\n'; return 1; }
    [[ -f "$ENVF" ]] && ok "$ENVF present" || { echo "  FAIL $ENVF missing"; printf 'DEPLOY VERIFY FAILED\n'; return 1; }
    # the whole .env gate (grammar, required keys, secret shapes, per-key rules) -
    # the same lib install.sh placed it with and the bootstrap starts the relay with.
    # --staged under DESTDIR: the admin group named there belongs to another host.
    # shellcheck disable=SC2086
    if problems="$(env_validate "$ENVF" "$SRC/$ENVDEFAULT" ${D:+--staged} "${REQUIRED_ENV[@]}")"; then
        ok "$ENVF validates with every REQUIRED_ENV key"
    else
        while IFS= read -r p; do [[ -n "$p" ]] && echo "  FAIL .env: $p"; done <<<"$problems"
        rc=1
    fi
    if grep -RIn -e "$DEV_ROOT" -e "$RETIRED_ROOT" -- "$ROOT_D/payload/" "$ENVF" 2>/dev/null; then
        echo "  FAIL a deployed file names the development share or the retired root (above)"
        rc=1
    else
        ok "no deployed file names the development share or the retired root"
    fi
    "$ROOT_D/payload/install.sh" --verify || rc=1
    if (( rc == 0 )); then printf '\nDEPLOY VERIFY OK\n'; else printf '\nDEPLOY VERIFY FAILED\n'; fi
    return $rc
}

do_uninstall() {
    [[ -x "$ROOT_D/payload/install.sh" ]] \
        || die "no installed payload at $ROOT_D/payload; nothing to uninstall"
    "$ROOT_D/payload/install.sh" --uninstall
}

do_remove() {
    [[ -x "$ROOT_D/payload/install.sh" ]] && "$ROOT_D/payload/install.sh" --uninstall || true
    local p
    for p in "$ROOT_D"/payload-*; do [[ -d "$p" ]] && remove_old_payload "$p"; done
    [[ -L "$ROOT_D/payload" ]] && { rm -f -- "$ROOT_D/payload"; say unlinked "$ROOT_D/payload"; }
    cat <<EOF

  KEPT: $ENVF, $ROOT_D itself, the $RELAY_GROUP group, the $RELAY_USER user,
  the guacd container image, and every OS package this script installed.
  --remove removes what this script COPIED. It does not un-provision a host:
  deleting a system uid that files elsewhere may still be owned by, or removing
  packages another service now depends on, is not something a deploy script
  should decide. Each is one deliberate command if you want it.
EOF
}

case "$ACTION" in
    deploy)    do_deploy ;;
    verify)    do_verify ;;
    uninstall) do_uninstall ;;
    remove)    do_remove ;;
esac
