#!/bin/bash
# SPDX-License-Identifier: BSD-3-Clause
#
# edy-rdp-selkies-start prepare|run|cleanup|reap <uid>
#
# The phases of one per-user Selkies desktop (docs/SELKIES.md, "The per-session unit"). Since 1.13.0 the
# desktop is the USER unit edy-rdp-selkies.service in the user's own systemd user manager (user@<uid>),
# not a system unit, so root-only work cannot be an ExecStartPre=+ any more: the root broker calls
# `prepare` and `cleanup` itself, and the user unit calls `run` and `reap`.
#   prepare  (root, from the broker) write the per-start random upstream password to
#            /run/edy-rdp-selkies-secret/<uid>.pw: owned by ROOT, mode 0600, with a POSIX ACL entry
#            for that ONE uid (u:<uid>:r--), in a root-owned directory. Selkies reads it (ACL), the
#            broker reads it (owner), the user can neither replace nor rewrite it, and it is never an
#            argument, an environment variable or a log line. Also writes <uid>.env (0644, root, NOT a
#            secret): the three settings the user unit needs from .env (the user cannot read .env).
#   run      (the user, from edy-rdp-selkies.service) exec Selkies in WebSocket mode with --host: it
#            shares THIS login's runtime directory and buses (XDG_RUNTIME_DIR=/run/user/<uid>, the
#            real session bus) instead of starting a private bus, and listens on a UNIX socket in that
#            runtime directory. Every feature v1 does not use is switched OFF here, on the command
#            line, so a changed Selkies default cannot switch one back on. Audio (EDY_RDP_SELKIES_AUDIO=on,
#            the default) goes through a PRIVATE null sink edy_rdp_selkies_<uid> created in the user's
#            Pulse server: PULSE_SINK points everything the desktop launches at it and only its
#            .monitor is captured, so the host's speakers and default sink are never involved. If that
#            sink cannot be made, audio is off (never the default monitor).
#   reap     (the user, ExecStopPost) kill what the desktop started OUTSIDE the unit's cgroup
#            (snap apps and `systemd-run --user --scope` shells live in their own scopes), then unload
#            the private audio sink.
#   cleanup  (root, from the broker) remove the password and settings files.
#
# WebRTC transport (docs/SELKIES.md, "WebRTC transport", since 1.26.1): the DESKTOP (never an application) can run Selkies in webrtc mode.
#   prepare <uid> <connection> <transport> <port> <ip>   transport websocket|webrtc; for webrtc the port (34900-34963: the Selkies UDP mux
#                                                         port AND the forwarder's public port) and the forwarder's listen address (an IPv4
#                                                         literal the broker took from its own allow-list), and <uid>.rtc.json, a LOCAL-ONLY
#                                                         ICE configuration (no STUN or TURN server at all: a third party is never offered)
#   run                                                   Selkies is given ONE ICE address, the host-only 10.251.79.1 on edywrtc0, and told
#                                                         to ignore every other interface; hostile or late-added interfaces are closed by
#                                                         the nft guard (hardening/edy-rdp-webrtc.nft) whatever this list says
#
# One-application sessions (docs/APPS.md, since 1.17.0) have the same four phases with an "-app" suffix and one more argument,
# the application id: prepare-app|run-app|cleanup-app|reap-app <uid> <app>. They run as the templated user unit
# edy-rdp-selkies-app@<app>.service, with their own socket, password, settings, private audio sink and instance file:
#   prepare-app <uid> <app> <audio on|off> <wm>   the validated profile JSON arrives on STDIN (never argv) and is stored root-owned, mode 0600,
#                                                 with an ACL entry for that one uid, beside the password: <uid>-app-<app>.{pw,env,json}
#   run-app     <uid> <app>                       `selkies session` with the launcher edy-rdp-selkies-app-exec as the session command
set -euo pipefail

phase="${1:?usage: edy-rdp-selkies-start prepare|run|cleanup|reap <uid>  |  prepare-app|run-app|cleanup-app|reap-app <uid> <app>}"
uid="${2:?uid}"
[[ "$uid" =~ ^[0-9]+$ ]] || { echo "bad uid" >&2; exit 2; }
app=""
case "$phase" in
  *-app)
    app="${3:?app id}"
    [[ "$app" =~ ^[a-z0-9][a-z0-9-]{0,47}$ ]] || { echo "bad app id" >&2; exit 2; } ;;
esac
SECRET_DIR="${EDY_RDP_SELKIES_SECRET_DIR:-/run/edy-rdp-selkies-secret}"   # the override exists for the unit tests
RUNTIME_ROOT="${EDY_RDP_SELKIES_RUNTIME_ROOT:-/run/user}"                 # likewise
tag="$uid"; SOCK_NAME=edy-rdp-selkies.sock; AUDIO_SINK="edy_rdp_selkies_$uid"
if [[ -n "$app" ]]; then tag="$uid-app-$app"; SOCK_NAME="edy-rdp-selkies-app-$app.sock"; AUDIO_SINK="edy_rdp_selkies_${uid}_app_$app"; fi
pwfile="$SECRET_DIR/$tag.pw"
envfile="$SECRET_DIR/$tag.env"
appfile="$SECRET_DIR/$tag.json"
RELAY_USER=edy-relay

# uid_policy UID - exit 2 with "denied" unless UID is a real login account.
uid_policy() {
    local u=$1 lo hi shell relay_uid
    lo="$(awk '$1=="UID_MIN"{print $2}' /etc/login.defs 2>/dev/null | tail -n1)"; lo="${lo:-1000}"
    hi="$(awk '$1=="UID_MAX"{print $2}' /etc/login.defs 2>/dev/null | tail -n1)"; hi="${hi:-60000}"
    [[ "$lo" =~ ^[0-9]+$ && "$hi" =~ ^[0-9]+$ ]] || { lo=1000; hi=60000; }
    if (( u == 0 || u < lo || u > hi )); then echo "denied: uid $u is outside the login range" >&2; return 2; fi
    relay_uid="$(id -u -- "$RELAY_USER" 2>/dev/null || true)"
    if [[ -n "$relay_uid" && "$u" == "$relay_uid" ]]; then echo "denied: uid $u is the relay account" >&2; return 2; fi
    shell="$(getent passwd -- "$u" | cut -d: -f7)" || shell=""
    getent passwd -- "$u" >/dev/null || { echo "denied: no such uid" >&2; return 2; }
    case "${shell##*/}" in nologin|false) echo "denied: uid $u has no login shell" >&2; return 2 ;; esac
    return 0
}

# The numbers of the WebRTC transport: ONE copy in webrtc/edy_rdp_webrtc.py, checked against these by tests/webrtc_test.py.
WEBRTC_PORT_MIN=34900; WEBRTC_PORT_MAX=34963; WEBRTC_IFACE=edywrtc0; WEBRTC_ADDR=10.251.79.1
SYS_NET="${EDY_RDP_SELKIES_SYS_NET:-/sys/class/net}"          # the override exists for the unit tests

# webrtc_args_ok TRANSPORT PORT IP - the strict validation of what the broker hands over (exit status only; the reason goes to stderr).
webrtc_args_ok() {
    local t=$1 p=$2 ip=$3 o
    case "$t" in
      websocket) [[ -z "$p$ip" ]] || { echo "a websocket desktop takes no webrtc port or address" >&2; return 1; }; return 0 ;;
      webrtc) ;;
      *) echo "bad transport (websocket|webrtc)" >&2; return 1 ;;
    esac
    [[ "$p" =~ ^[0-9]{5}$ ]] && (( 10#$p >= WEBRTC_PORT_MIN && 10#$p <= WEBRTC_PORT_MAX )) || { echo "bad webrtc port" >&2; return 1; }
    [[ "$ip" =~ ^([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})$ ]] || { echo "bad webrtc address" >&2; return 1; }
    for o in 1 2 3 4; do (( 10#${BASH_REMATCH[o]} <= 255 )) || { echo "bad webrtc address" >&2; return 1; }; done
    [[ "$ip" != "$WEBRTC_ADDR" && "$ip" != 127.* && "$ip" != 0.* && "$ip" != 169.254.* ]] || { echo "refused webrtc address" >&2; return 1; }
    return 0
}

# audio_unload_stale - unload every module-null-sink of THIS uid's private sink (matched by its sink_name
# argument, exact token), best effort and bounded. Never touches any other module or the default sink.
audio_unload_stale() {
    command -v pactl >/dev/null 2>&1 || return 0
    local id name args
    while IFS=$'\t' read -r id name args; do
        [[ "$name" == module-null-sink ]] || continue
        case " $args " in *" sink_name=$AUDIO_SINK "*) timeout 5 pactl unload-module "$id" >/dev/null 2>&1 || true ;; esac
    done < <(timeout 5 pactl list short modules 2>/dev/null || true)
    return 0
}


# ---- Shims (docs/SHIMS.md, since 1.18.0) --------------------------------------------------------------------------------------
# Everything that used to be a one-off here (the X11-only environment and the Wayland decoy, the no-portals variables of This login,
# the snap-readable X cookie copy and xhost grant, the companion's activation environment and stuck-portal recovery, the Log off panel
# pin, the Selkies-only desktop entries) is now a shipped shim in shims/*.yaml, applied by ONE engine (edy-rdp-selkies-shim) as this
# user. The phases below only call it: `run` for the environment, the background helper `x11-session` once Xvfb is up,
# `x11-activate` (the application launcher, synchronously) and `reap`. Root steps never run here (edy-rdp-selkies-shim@.service).
shim_cmd() {
    local s="${EDY_RDP_SELKIES_SHIM:-${0%/*}/edy-rdp-selkies-shim}"
    [[ -x "$s" ]] || s="$s.py"
    printf '%s\n' "$s"
}
PROC_ROOT="${EDY_RDP_SELKIES_PROC:-/proc}"       # the override exists for the unit tests
proc_environ() {                                 # $1 = a /proc/<pid> dir -> its environment, one NAME=value per line. Silent and false when it is
    # not readable: a process of our uid can still refuse (non-dumpable, snap-confine, sandbox, exited meanwhile). The error is the SHELL's
    # own ("line N: /proc/<pid>/environ: Permission denied" is printed by the failed `<` redirection, BEFORE a later `2>/dev/null` on the
    # command applies), so the test and the redirections are done in a group whose stderr is closed first.
    [[ -O "$1" && -r "$1/environ" ]] || return 1
    { tr '\0' '\n' < "$1/environ"; } 2>/dev/null
}
shim_session() { if [[ -n "$app" ]]; then printf 'app --app %s' "$app"; else printf 'desktop'; fi; }

case "$phase" in
  prepare|prepare-app)
    uid_policy "$uid" || exit 2
    audio="${EDY_RDP_SELKIES_AUDIO:-on}"                       # strict, before anything is written
    wm=selkies
    connection="${3:-adaptive}"                                # the desktop's Connection profile (prepare <uid> <connection>)
    if [[ -n "$app" ]]; then audio="${4:-$audio}"; wm="${5:-selkies}"; connection="${6:-adaptive}"; fi
    [[ "$connection" == adaptive || "$connection" == lan ]] || { echo "bad connection profile (adaptive|lan)" >&2; exit 2; }
    transport=websocket; wr_port=""; wr_ip=""
    if [[ -z "$app" ]]; then
        transport="${4:-websocket}"; wr_port="${5:-}"; wr_ip="${6:-}"
        webrtc_args_ok "$transport" "$wr_port" "$wr_ip" || exit 2
    fi
    [[ "$audio" == on || "$audio" == off ]] || { echo "bad EDY_RDP_SELKIES_AUDIO (on|off)" >&2; exit 2; }
    [[ "$wm" == selkies || "$wm" == openbox || "$wm" == matchbox ]] || { echo "bad window manager" >&2; exit 2; }
    umask 077
    command -v setfacl >/dev/null 2>&1 || { echo "setfacl (package acl) is required" >&2; exit 3; }
    install -d -m 0755 -o root -g root -- "$SECRET_DIR"
    tmp="$(mktemp -p "$SECRET_DIR" ".pw.XXXXXX")"
    head -c 36 /dev/urandom | base64 | tr -d '/+=\n' > "$tmp"
    chown root:root -- "$tmp"; chmod 0600 -- "$tmp"
    if ! setfacl -m "u:$uid:r--" -- "$tmp" || ! getfacl -cpn -- "$tmp" | grep -qx "user:$uid:r--"; then
        rm -f -- "$tmp"; echo "could not set the per-uid ACL on the password file" >&2; exit 3
    fi
    mv -f -- "$tmp" "$pwfile"
    if [[ -n "$app" ]]; then
        # the profile, validated by the broker, arrives on stdin: never on a command line. Root-owned, 0600, readable by this ONE uid.
        tmp="$(mktemp -p "$SECRET_DIR" ".app.XXXXXX")"
        head -c 65536 > "$tmp"
        chown root:root -- "$tmp"; chmod 0600 -- "$tmp"
        if [[ ! -s "$tmp" ]] || ! setfacl -m "u:$uid:r--" -- "$tmp" || ! getfacl -cpn -- "$tmp" | grep -qx "user:$uid:r--"; then
            rm -f -- "$tmp" "$pwfile"; echo "could not store the application profile" >&2; exit 3
        fi
        mv -f -- "$tmp" "$appfile"
    fi
    # The user unit cannot read .env: hand it the three non-secret settings it needs. Values are
    # validated here (no quote, backslash or newline can reach an EnvironmentFile line).
    bin="${EDY_RDP_SELKIES_BIN:-/opt/selkies/bin/selkies}"
    sess="${EDY_RDP_SELKIES_SESSION:-desktop}"
    [[ "$bin" =~ ^/[A-Za-z0-9_./+-]+$ ]] || { echo "bad EDY_RDP_SELKIES_BIN" >&2; exit 2; }
    [[ "$sess" =~ ^[A-Za-z0-9_./\ -]+$ ]] || { echo "bad EDY_RDP_SELKIES_SESSION" >&2; exit 2; }
    tmp="$(mktemp -p "$SECRET_DIR" ".env.XXXXXX")"
    printf 'EDY_RDP_SELKIES_BIN="%s"\nEDY_RDP_SELKIES_SESSION="%s"\nEDY_RDP_SELKIES_AUDIO="%s"\nEDY_RDP_SELKIES_CONNECTION="%s"\n' "$bin" "$sess" "$audio" "$connection" > "$tmp"
    if [[ "$transport" == webrtc ]]; then
        printf 'EDY_RDP_SELKIES_TRANSPORT="webrtc"\nEDY_RDP_SELKIES_WEBRTC_PORT="%s"\nEDY_RDP_SELKIES_WEBRTC_IP="%s"\n' "$wr_port" "$wr_ip" >> "$tmp"
        # a LOCAL-ONLY ICE configuration: no STUN or TURN server of anybody's. (Selkies would otherwise hand the browser Google's, Cloudflare's and
        # OpenRelay's.) Not a secret: 0644, root-owned, next to the env file.
        printf '{"lifetimeDuration":"86400s","iceServers":[],"blockStatus":"NOT_BLOCKED","iceTransportPolicy":"all"}\n' > "$SECRET_DIR/$tag.rtc.json"
        chmod 0644 -- "$SECRET_DIR/$tag.rtc.json"
    fi
    [[ -z "$app" ]] || printf 'EDY_RDP_SELKIES_APP_WM="%s"\n' "$wm" >> "$tmp"
    chown root:root -- "$tmp"; chmod 0644 -- "$tmp"
    mv -f -- "$tmp" "$envfile"
    ;;
  cleanup|cleanup-app)
    rm -f -- "$pwfile" "$envfile" "$appfile" "$SECRET_DIR/$tag.rtc.json"
    ;;
  x11-session|x11-session-app)
    # the background helper of `run` (and the unit tests' entry): args after the uid [app]: the session PID
    pid="${3:-}"; [[ -z "$app" ]] || pid="${4:-}"
    # shellcheck disable=SC2046
    exec "$(shim_cmd)" user display $(shim_session) "$pid"
    ;;
  x11-activate|x11-activate-app)
    # SYNCHRONOUS, run by the application launcher (edy-rdp-selkies-app-exec) once Xvfb is up and BEFORE it starts the window manager
    # or the program, with DISPLAY and XAUTHORITY of the session in its environment. Companion only (a no-op for This login).
    [[ -n "${DISPLAY:-}" ]] || exit 0
    # shellcheck disable=SC2046
    exec "$(shim_cmd)" user activate $(shim_session)
    ;;
  reap|reap-app)
    # Runs as the user in ExecStopPost, after the unit's cgroup was killed. Everything the desktop
    # started carries EDY_RDP_SELKIES_INVOCATION=<this unit run's id> in its environment; the
    # ones that escaped the cgroup (snap scopes, systemd-run --scope shells) are found by it.
    # Best effort: a program that scrubs its environment (snap-confine does for some variables)
    # is not found, and a dbus-activated service (it gets the user manager's environment) is not ours.
    audio_unload_stale                                          # the private sink goes with the desktop (best effort)
    # shellcheck disable=SC2046
    "$(shim_cmd)" user reap $(shim_session) || true             # the cookie copy, the record; the activation environment handed on
    inv="${INVOCATION_ID:-}"
    [[ -n "$inv" ]] || exit 0
    want="EDY_RDP_SELKIES_INVOCATION=$inv"
    self=$$
    kill_matching() {
        local sig=$1 d p
        for d in "$PROC_ROOT"/[0-9]*; do
            p=${d#"$PROC_ROOT"/}
            [[ "$p" != "$self" && "$p" != "$PPID" ]] || continue
            if proc_environ "$d" | grep -qxF -- "$want"; then kill "-$sig" "$p" 2>/dev/null || true; fi
        done
    }
    kill_matching TERM
    sleep 2
    kill_matching KILL
    ;;
  run|run-app)
    uid_policy "$uid" || exit 2
    [[ "$(id -u)" == "$uid" ]] || { echo "must run as uid $uid" >&2; exit 2; }
    BIN="${EDY_RDP_SELKIES_BIN:-/opt/selkies/bin/selkies}"
    SESSION="${EDY_RDP_SELKIES_SESSION:-desktop}"
    AUDIO="${EDY_RDP_SELKIES_AUDIO:-on}"
    [[ "$SESSION" =~ ^[A-Za-z0-9_./\ -]+$ ]] || { echo "bad EDY_RDP_SELKIES_SESSION" >&2; exit 2; }
    [[ "$AUDIO" == on || "$AUDIO" == off ]] || { echo "bad EDY_RDP_SELKIES_AUDIO (on|off)" >&2; exit 2; }
    CONNECTION="${EDY_RDP_SELKIES_CONNECTION:-adaptive}"
    [[ "$CONNECTION" == adaptive || "$CONNECTION" == lan ]] || { echo "bad EDY_RDP_SELKIES_CONNECTION (adaptive|lan)" >&2; exit 2; }
    TRANSPORT="${EDY_RDP_SELKIES_TRANSPORT:-websocket}"; WR_PORT="${EDY_RDP_SELKIES_WEBRTC_PORT:-}"; WR_IP="${EDY_RDP_SELKIES_WEBRTC_IP:-}"
    [[ -z "$app" || "$TRANSPORT" == websocket ]] || { echo "an application session runs over WebSocket only" >&2; exit 2; }
    webrtc_args_ok "$TRANSPORT" "$WR_PORT" "$WR_IP" || exit 2
    [[ -x "$BIN" ]] || { echo "selkies not installed ($BIN)" >&2; exit 3; }
    [[ -r "$pwfile" ]] || { echo "password file missing" >&2; exit 3; }
    [[ -z "$app" || -r "$appfile" ]] || { echo "application profile missing" >&2; exit 3; }
    # THE USER'S OWN LOGIN SESSION: the real runtime directory and the real session bus, so snap
    # tracking, systemd user scopes, portals and D-Bus activation work. Anything else is refused.
    rt="${XDG_RUNTIME_DIR:?}"
    [[ "$rt" == "$RUNTIME_ROOT/$uid" ]] || { echo "XDG_RUNTIME_DIR is $rt, not the user's $RUNTIME_ROOT/$uid (not started by the user manager?)" >&2; exit 3; }
    [[ -S "$rt/bus" ]] || { echo "no user session bus at $rt/bus" >&2; exit 3; }
    export DBUS_SESSION_BUS_ADDRESS="unix:path=$rt/bus"
    # The user manager's environment may carry the DISPLAY of the user's local desktop: nothing started
    # here may open on it. (Selkies sets its own DISPLAY; a stray WAYLAND_DISPLAY would win over it.)
    unset DISPLAY WAYLAND_DISPLAY XAUTHORITY SESSION_MANAGER XDG_SESSION_ID XDG_SESSION_PATH XDG_SESSION_CLASS \
          XDG_SESSION_TYPE XDG_SESSION_DESKTOP XDG_CURRENT_DESKTOP XDG_VTNR XDG_SEAT DESKTOP_SESSION GDMSESSION \
          GNOME_SETUP_DISPLAY GNOME_DESKTOP_SESSION_ID
    export EDY_RDP_SELKIES_INVOCATION="${INVOCATION_ID:-}"      # lets `reap` find what escaped the cgroup
    # THE ENVIRONMENT IS THE SHIMS' (docs/SHIMS.md): x11-env (X11 only, DISABLE_WAYLAND, the WAYLAND_DISPLAY decoy that is never a
    # socket), no-portals-login (This login only: GDK_DEBUG appended, GTK_USE_PORTAL, GIO_USE_PORTALS, ADW_DISABLE_PORTAL; the Separate
    # account keeps its portals and gets companion-activation-env instead), the Selkies-only desktop entries (Firefox profile, Settings
    # and Extensions hidden) and the Log off pin on the panel. They are applied as THIS user by one engine and come back as NUL-separated
    # NAME=value / -NAME records. FAIL CLOSED: if a shipped shim cannot load, the session does not start (without x11-env an application
    # could open on the host's own screen). The Selkies-only data dir comes first; the shims' own override dir goes in front of it.
    export XDG_DATA_DIRS="${EDY_RDP_SELKIES_DATA_DIR:-/usr/share/edy-rdp/selkies-desktop}:${XDG_DATA_DIRS:-/usr/local/share:/usr/share}"
    [[ -z "$app" ]] || export EDY_RDP_SELKIES_APP_FILE="$appfile"
    recs="$(mktemp)" || exit 3
    # shellcheck disable=SC2046
    "$(shim_cmd)" user env $(shim_session) > "$recs" || { rm -f -- "$recs"; echo "the shim engine failed (see above): not starting" >&2; exit 3; }
    while IFS= read -r -d '' rec; do
        case "$rec" in -*) unset "${rec#-}" ;; *=*) export "$rec" ;; esac
    done < "$recs"
    rm -f -- "$recs"
    # cookie copy for snap apps + xhost grant + (companion) activation environment: needs the display number, so it runs beside
    # Selkies. `exec` below keeps this PID, which the helper watches.
    "${BASH_SOURCE[0]}" "x11-session${app:+-app}" "$uid" ${app:+"$app"} "$$" </dev/null >/dev/null 2>&1 &
    disown 2>/dev/null || true
    sock="$rt/$SOCK_NAME"
    rm -f -- "$sock"                                            # a stale socket of a crashed run
    if [[ -n "$app" ]]; then
        # One application alone. The session command is the launcher (a plain path and the id: Selkies splits the string like a shell).
        # '--desktop=false|locked' keeps the panel off even when the user's saved choice in ~/.config/selkies-wm/session says "desktop"
        # (that file belongs to the desktop session and is never written here); '--wm-maximize=true|locked' keeps the window
        # filling the stream. --app-restart=false is NOT enough to stop Selkies restarting an exited command: the launcher stops
        # this unit itself when the application exits. Another window manager (openbox, matchbox) is started by the launcher, so
        # Selkies' own is not asked for; one that is not installed falls back to Selkies' own.
        WM="${EDY_RDP_SELKIES_APP_WM:-selkies}"
        case "$WM" in
          openbox) command -v openbox >/dev/null 2>&1 || WM=selkies ;;
          matchbox) command -v matchbox-window-manager >/dev/null 2>&1 || WM=selkies ;;
          selkies) ;;
          *) WM=selkies ;;
        esac
        export EDY_RDP_SELKIES_APP_WM="$WM"
        # upstream-patch: selkies/0021
        sess=(--session "${EDY_RDP_SELKIES_APP_EXEC:-${0%/*}/edy-rdp-selkies-app-exec} $app" '--desktop=false|locked' --session-switch=false --app-restart=false)
        if [[ "$WM" == selkies ]]; then sess+=(--wm '--wm-maximize=true|locked'); fi
    elif [[ "$SESSION" == desktop ]]; then sess=(--desktop); else sess=(--session "$SESSION"); fi
    # Audio: a private null sink in the user's Pulse server; ONLY its monitor is ever captured. On any
    # failure audio stays off. The default sink / default monitor / a physical device are never used.
    audio_args=(--audio-enabled=false)
    if [[ "$AUDIO" == on ]]; then
        if ! command -v pactl >/dev/null 2>&1; then
            echo "edy-rdp-selkies: audio off: pactl not found" >&2
        elif ! timeout 5 pactl info >/dev/null 2>&1; then
            echo "edy-rdp-selkies: audio off: no sound server answers" >&2
        else
            audio_unload_stale
            if timeout 5 pactl load-module module-null-sink "sink_name=$AUDIO_SINK" \
                   "sink_properties=device.description=Remote_desktop_(Selkies)" >/dev/null 2>&1; then
                export PULSE_SINK="$AUDIO_SINK"
                audio_args=(--audio-enabled=true --audio-on-start=true "--audio-device-name=$AUDIO_SINK.monitor")
            else
                echo "edy-rdp-selkies: audio off: could not create the private sink $AUDIO_SINK" >&2
            fi
        fi
    fi
    # Connection profile (docs/SELKIES.md, "Connection profile"). adaptive adds nothing: Selkies' own congestion control. lan holds a fixed
    # rate: --congestion-control=false keeps the chosen bitrate whatever the path carries; --video-bitrate=12000,1000-50000 is "initial,min-max"
    # in kbps (12 Mbit/s to begin with, the sidebar slider 1 to 50 Mbit/s). A fixed list, never built from input.
    conn_args=()
    if [[ "$CONNECTION" == lan ]]; then conn_args=(--congestion-control=false --video-bitrate=12000,1000-50000); fi
    # Encoder (docs/SELKIES.md, "Encoder choice"): a LIST, never a single value. One value makes Selkies send encoder {allowed:[that one],
    # overridden:true} and the client then draws no Encoder menu; a list is an allow-list whose FIRST entry is the default, so new sessions
    # (desktops and single applications alike) start on H.264 on the CPU (--use-cpu=true, unchanged) and the user can pick another in
    # Video Settings. The client greys out what its browser cannot decode. A fixed string, never built from input.
    # Transport (docs/SELKIES.md, "WebRTC transport"). websocket (the default) is exactly what it always was. webrtc: media, audio and input over
    # UDP, only the signalling over the (brokered) WebSocket /api/webrtc/signaling/. Selkies gets ONE ICE address (edywrtc0, 10.251.79.1) and ignores
    # every other interface; the mux port is the forwarder's public port; --webrtc-public-ip is the address the browser used (so the candidate it is
    # offered is the forwarder's); ICE-lite (the server only answers checks); no STUN/TURN anywhere (rtc config file, and the STUN host is the dead
    # host-only address, so Selkies never contacts a third party). --enable-dual-mode keeps /api/websockets served too, so the broker can switch
    # a desktop whose WebRTC did not connect to WebSocket WITHOUT ending it (docs/SELKIES.md).
    mode_args=(--mode=websockets --enable-dual-mode=false)
    encoders=h264enc,h265enc,vp8enc,vp9enc,av1enc,jpeg
    if [[ "$TRANSPORT" == webrtc ]]; then
        [[ -d "$SYS_NET/$WEBRTC_IFACE" ]] || { echo "the WebRTC transport is not set up: no interface $WEBRTC_IFACE (edy-rdp-webrtc-net.service)" >&2; exit 3; }
        [[ -r "$SECRET_DIR/$tag.rtc.json" ]] || { echo "the ICE configuration file is missing" >&2; exit 3; }
        ignore=""
        for d in "$SYS_NET"/*; do
            n="${d##*/}"
            [[ "$n" != "$WEBRTC_IFACE" && "$n" =~ ^[A-Za-z0-9_.:-]+$ ]] || continue
            ignore+="${ignore:+,}$n"
        done
        mode_args=(--mode=webrtc --enable-dual-mode=true --webrtc-udp-mux-port="$WR_PORT" --webrtc-ice-lite --webrtc-public-ip="$WR_IP"
                   "--webrtc-ignore-interfaces=$ignore" "--rtc-config-json=$SECRET_DIR/$tag.rtc.json" --stun-host="$WEBRTC_ADDR" --stun-port=3478)
        encoders=h264enc,h265enc,vp8enc,vp9enc,av1enc        # the same list WITHOUT jpeg (WebSocket-only): H.264 stays first, so it stays the default
    fi
    # upstream-patch: selkies/0020, selkies/0022, selkies/0028
    exec "$BIN" session --host "${sess[@]}" \
      "${mode_args[@]}" \
      --use-cpu=true "--encoder=$encoders" \
      --unix-socket="$sock" \
      --enable-basic-auth=true --basic-auth-user=edy --basic-auth-password-file="$pwfile" \
      --enable-resize=true --enable-clipboard=true \
      "${audio_args[@]}" "${conn_args[@]}" --microphone-enabled=false \
      --webcam-enabled=false --gamepad-enabled=false --uinput-gamepad=false --publish-input-devices=false \
      --printing-enabled=false --file-transfers=none \
      --command-enabled=false \
      --enable-sharing=false --enable-collab=false --enable-shared=false \
      --enable-player2=false --enable-player3=false --enable-player4=false \
      --second-screen=false --pelorus=false --enable-metrics-http=false \
      --ui-show-sidebar=true --ui-show-core-buttons=false --ui-show-logo=false \
      --ui-sidebar-show-files=false --ui-sidebar-show-apps=false --ui-sidebar-show-sharing=false \
      --ui-sidebar-show-gamepads=false --ui-sidebar-show-webcam=false --ui-sidebar-show-audio-settings=false
    ;;
  *) echo "unknown phase $phase" >&2; exit 2 ;;
esac
