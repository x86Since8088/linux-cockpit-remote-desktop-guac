#!/usr/bin/python3
# SPDX-License-Identifier: BSD-3-Clause
#
# edy-rdp-selkies-shim -- the command-line entry of the shim engine (docs/SHIMS.md).
#
#   USER level (run as the run-as user, inside the Selkies session; they only ever run user-class steps):
#     user env <desktop|app> [--app ID]        the start script's `run` phase: writes NUL-separated NAME=value / -NAME records on stdout
#     user display <desktop|app> [--app ID] <pid>   the start script's background helper (cookie copy, activation env, xhost)
#     user activate <desktop|app> [--app ID]   synchronous activation env (the application launcher's `x11-activate-app`)
#     user reap <desktop|app> [--app ID]       ExecStopPost: cleanup
#     wrap <shim-id> [args...]                 run the program of a shim's `wrapper` step (the Selkies-only desktop entries use it)
#   ROOT level (ONLY in edy-rdp-selkies-shim@<tag>.service; they only ever run root-class steps):
#     root apply <tag> | root cleanup <tag>
#   Anyone, read-only:
#     list [--json]                            every loaded shim, its file and its validation result
#     check [--owner-uid N] [--run-uid M] [--session desktop|app] [--exec NAME] [--snap NAME] [--app-id ID] [--enable ID] [--disable ID]
#                                              a DRY RUN: which shims would apply, why one would not, the mounts it would make. Changes nothing.
# edy-rdp:schema shim
import json
import logging
import os
import pwd
import sys

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
import edy_rdp_apps as A            # noqa: E402
import edy_rdp_companion as C       # noqa: E402
import edy_rdp_shims as S           # noqa: E402
import edy_rdp_shim_run as R        # noqa: E402

LIBEXEC = os.environ.get("EDY_RDP_SELKIES_LIBEXEC") or os.path.dirname(os.path.abspath(sys.argv[0]))
SECRET_DIR = os.environ.get("EDY_RDP_SELKIES_SECRET_DIR", R.SECRET_DIR_DEFAULT)
load_all, mapping, user_context = R.load_all, R.mapping, R.user_context


def parse_session(argv):
    if not argv or argv[0] not in ("desktop", "app"):
        raise SystemExit(2)
    session, app_id, rest = argv[0], None, argv[1:]
    if rest[:1] == ["--app"]:
        app_id, rest = rest[1] if len(rest) > 1 else None, rest[2:]
    if session == "app" and not (app_id and S.APP_ID_RE.match(app_id)):
        raise SystemExit(2)
    return session, app_id, rest


def cmd_user(argv):
    if not argv:
        return 2
    what, rest = argv[0], argv[1:]
    session, app_id, rest = parse_session(rest)
    ctx, entries, loaded = user_context(session, app_id)
    if what == "env":
        bad = [r for r in loaded.report if r["source"] == "shipped" and not r["ok"]]
        if bad or not loaded.shims:                  # FAIL CLOSED: without the shipped shims (x11-env above all) an app could open on the host's screen
            print("edy-rdp-selkies-shim: refusing to start: a shipped shim did not load (%s)" % (
                "; ".join("%s: %s" % (os.path.basename(r["file"]), r["error"]) for r in bad) or "none found"), file=sys.stderr)
            return 3
        records = R.run_env_stage(entries, ctx, dict(os.environ), LIBEXEC)
        sys.stdout.buffer.write(R.format_records(records))
        sys.stdout.buffer.flush()
        return 0
    if what == "display":
        pid = int(rest[0]) if rest and rest[0].isdigit() else None
        return display_helper(ctx, entries, pid)
    if what == "activate":
        disp = os.environ.get("DISPLAY")
        if not disp:
            return 0
        R.activate(entries, ctx, disp, os.environ.get("XAUTHORITY", ""))
        return 0
    if what == "reap":
        R.run_reap_stage(entries, ctx)
        return 0
    return 2


def display_helper(ctx, entries, sp):
    """Wait for the session's X display (found through the unit run's invocation id), then run the display stage."""
    import time
    proc = os.environ.get("EDY_RDP_SELKIES_PROC", "/proc")
    wait = int(os.environ.get("EDY_RDP_SELKIES_X11_WAIT", "120") or 120)
    inv = os.environ.get("INVOCATION_ID", "")
    disp, i = None, 0
    while True:
        disp = R.find_display(proc, inv)
        if disp:
            break
        i += 1
        if i > wait * 5:
            return 0
        if sp:
            try:
                os.kill(sp, 0)
            except OSError:
                return 0
        time.sleep(0.2)
    cookie = os.environ.get("EDY_RDP_SELKIES_XAUTH_SRC") or os.path.join(ctx.runtime_dir, "Xauthority")
    try:
        user = pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        user = ""
    R.run_display_stage(entries, ctx, disp, cookie, user)
    return 0


def cmd_wrap(argv):
    if not argv or not S.SHIM_ID_RE.match(argv[0]):
        return 2
    _, loaded = load_all()
    shim = loaded.shims.get(argv[0])
    if shim is None:
        print("edy-rdp-selkies-shim: no such shim %s" % argv[0], file=sys.stderr)
        return 127
    uid = os.getuid()
    ctx = S.Ctx.build(uid, uid, "app", "wrap", None, pwd.getpwuid, "/run/user", lenient_owner=True)
    if os.environ.get("XDG_RUNTIME_DIR"):
        ctx.runtime_dir = os.environ["XDG_RUNTIME_DIR"]
    try:
        return R.run_wrapper(shim, ctx, argv[1:], os.environ)
    except S.ShimError as e:
        print("edy-rdp-selkies-shim: %s" % e, file=sys.stderr)
        return 127


def cmd_root(argv):
    if len(argv) != 2 or argv[0] not in ("apply", "cleanup") or os.geteuid() != 0:
        print("edy-rdp-selkies-shim root apply|cleanup <tag> (root only)", file=sys.stderr)
        return 2
    action, tag = argv
    try:
        R.parse_tag(tag)
    except S.ShimError:
        return 2
    import edy_rdp_mounts as M
    _, loaded = load_all()
    mapp = C.read_mapping(C.COMPANION_FILE, 0)
    ops = M.Mounts()
    result_path = os.path.join(SECRET_DIR, tag + ".shims.result")
    try:
        if action == "apply":
            rc, res = R.apply_root(tag, SECRET_DIR, loaded.shims, mapp, ops)
            _write_result(result_path, res)
            return rc
        return R.cleanup_root(tag, SECRET_DIR, loaded.shims, mapp, ops)
    except (S.ShimError, OSError, ValueError) as e:
        logging.getLogger("edy-rdp-selkies-shim").error("%s %s refused: %s", action, tag, e)
        if action == "apply":
            _write_result(result_path, {"ok": False, "reason": "refused", "message": str(e)[:200]})
        return 1


def _write_result(path, res):
    try:
        fd = os.open(path + ".new", os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(res, fh)
        os.replace(path + ".new", path)
    except OSError as e:
        logging.getLogger("edy-rdp-selkies-shim").error("cannot write the result file %s: %s", path, e)   # the broker then reports result-missing


def cmd_list(argv):
    sch, loaded = load_all()
    out = {"shims": [{"id": i, "title": s["title"], "source": s["x-source"], "file": s["x-file"]} for i, s in sorted(loaded.shims.items())],
           "report": loaded.report}
    if "--json" in argv:
        print(json.dumps(out, indent=1))
    else:
        for r in loaded.report:
            print("%-8s %-3s %s%s" % (r["source"], "ok" if r["ok"] else "BAD", r["file"], "" if r["ok"] else "  " + str(r["error"])))
    return 0 if all(r["ok"] for r in loaded.report) else 1


def cmd_check(argv):
    """A dry run for a test account: nothing is mounted, written or started."""
    opts = {"--owner-uid": None, "--run-uid": None, "--session": "app", "--exec": "steam", "--snap": "steam", "--app-id": "steam"}
    enable, disable = [], []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("--enable", "--disable") and i + 1 < len(argv):
            (enable if a == "--enable" else disable).append(argv[i + 1])
        elif a in opts and i + 1 < len(argv):
            opts[a] = argv[i + 1]
        else:
            print("unknown option %s" % a, file=sys.stderr)
            return 2
        i += 2
    uid = os.getuid()
    owner = int(opts["--owner-uid"] or uid)
    run = int(opts["--run-uid"] or 0) or next((c for o, (c, _n) in mapping().items() if o == owner), None)
    if run is None:
        print("uid %d has no Separate account in /etc/edy-rdp/companions; give --run-uid" % owner, file=sys.stderr)
        return 2
    ctx = S.Ctx.build(owner, run, opts["--session"], opts["--app-id"], {"id": opts["--app-id"], "command": [opts["--exec"]]}, pwd.getpwuid,
                      lenient_owner=True)
    ctx.app["snap"] = opts["--snap"] if opts["--snap"] != "-" else None
    _, loaded = load_all()
    toggles = {i: True for i in enable}
    toggles.update({i: False for i in disable})
    probe = S.Probe()
    out = {"owner_uid": owner, "run_uid": run, "owner_home": ctx.owner_home, "run_home": ctx.run_home, "kernel": os.uname().release,
           "owner_home_fs": probe.fstype(ctx.owner_home), "shims": []}
    for e in S.select(loaded.shims, ctx, toggles, probe):
        d = S.public_entry(e)
        plan = []
        for verb, p in S.steps_of(e["shim"], "steps", session=ctx.session):
            try:
                row = {"verb": verb, "class": S.step_class(verb, p)}
                for f, t in S.step_paths(verb, p):
                    row[f] = S.expand(t, ctx)
                plan.append(row)
            except S.ShimError as ex:
                plan.append({"verb": verb, "error": str(ex)})
        d["steps"] = plan
        out["shims"].append(d)
    print(json.dumps(out, indent=1))
    return 0


def main(argv):
    logging.basicConfig(level=logging.INFO, format="edy-rdp-selkies-shim: %(levelname)s %(message)s", stream=sys.stderr)
    if not argv:
        print(__doc__ if __doc__ else "usage", file=sys.stderr)
        return 2
    cmd, rest = argv[0], argv[1:]
    fn = {"user": cmd_user, "wrap": cmd_wrap, "root": cmd_root, "list": cmd_list, "check": cmd_check}.get(cmd)
    if fn is None:
        print("usage: edy-rdp-selkies-shim user|wrap|root|list|check ...", file=sys.stderr)
        return 2
    try:
        return fn(rest)
    except S.ShimError as e:
        print("edy-rdp-selkies-shim: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
