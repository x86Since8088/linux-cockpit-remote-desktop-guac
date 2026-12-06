#!/bin/bash
# SPDX-License-Identifier: BSD-3-Clause
#
# edy-rdp-selkies-firefox [firefox args...]
#
# Firefox INSIDE the Selkies desktop, with its own profile "selkies". The Selkies-only desktop entry
# firefox_firefox.desktop (same id as the snap's, so it shadows it only inside Selkies) runs this.
# Without it a launch from the Selkies desktop goes through Firefox's remote protocol (the shared session
# bus / the snap's shared profile) and opens a window in the user's Firefox on the PHYSICAL desktop.
# A separate profile has its own remote instance, so the window opens on the Selkies display; a second launch
# reuses that instance. The physical Firefox and its profile are never touched.
set -u
PROFILE="${EDY_RDP_SELKIES_FF_PROFILE:-selkies}"

# ff_find - the Firefox to run: the snap launcher first, then firefox on PATH.
ff_find() {
    if [[ -n "${EDY_RDP_SELKIES_FF_BIN:-}" ]]; then echo "$EDY_RDP_SELKIES_FF_BIN"; return 0; fi     # unit tests
    if [[ -x /snap/bin/firefox ]]; then echo /snap/bin/firefox; return 0; fi
    command -v firefox 2>/dev/null
}

# ff_ini - the profiles.ini of the Firefox that ff_find returned (the snap keeps its own under ~/snap).
ff_ini() {
    local bin=$1
    if [[ "$bin" == /snap/* ]]; then echo "${EDY_RDP_SELKIES_FF_HOME:-$HOME}/snap/firefox/common/.mozilla/firefox/profiles.ini"
    else echo "${EDY_RDP_SELKIES_FF_HOME:-$HOME}/.mozilla/firefox/profiles.ini"; fi
}

# ff_has_profile INI NAME - true if INI has a [Profile*] section with exactly Name=NAME.
ff_has_profile() { [[ -f "$1" ]] && grep -qx -- "Name=$2" "$1"; }

# ff_xauth BIN - the snap's confinement cannot read the Selkies X server's cookie ($XDG_RUNTIME_DIR/Xauthority: the
# desktop interface only allows ~/.Xauthority and the mutter/gdm names), so Firefox failed with "cannot open display".
# Give it a copy (the user's own, 0600) in the snap's own data dir, which it can read, and point XAUTHORITY there.
ff_xauth() {
    local bin=$1 dst
    [[ "$bin" == /snap/* && -n "${XAUTHORITY:-}" && -r "$XAUTHORITY" ]] || return 0
    dst="${EDY_RDP_SELKIES_FF_HOME:-$HOME}/snap/firefox/common/.edy-rdp-selkies-xauthority"
    mkdir -p -- "${dst%/*}" 2>/dev/null || return 0
    ( umask 077; cp -f -- "$XAUTHORITY" "$dst" ) 2>/dev/null && export XAUTHORITY="$dst"
    return 0
}

main() {
    local bin ini
    bin="$(ff_find)" || { echo "edy-rdp-selkies-firefox: firefox not found" >&2; return 127; }
    ff_xauth "$bin"
    ini="$(ff_ini "$bin")"
    if ! ff_has_profile "$ini" "$PROFILE"; then
        "$bin" -CreateProfile "$PROFILE" >/dev/null 2>&1 || echo "edy-rdp-selkies-firefox: could not create profile $PROFILE" >&2
    fi
    # NOT --new-instance: that makes a second launch fail with "Firefox is already running" (profile lock). Plain -P keys the
    # remote protocol by profile: it starts the selkies instance here, and a later launch opens a window in it. Verified
    # live with the physical Firefox running: it never routes to the physical instance.
    exec "$bin" -P "$PROFILE" "$@"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then main "$@"; fi
