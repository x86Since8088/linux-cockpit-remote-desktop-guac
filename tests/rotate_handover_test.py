#!/usr/bin/env python3
"""rotate/edy-rdp-rotate-rdplogin.sh against stubs on PATH (I130): the door key stays
off every command line and out of the log, and after the 3390 daemon restart the
handover helper of each remote graphical session is restarted. Nothing on the host is
touched. Also the headless gate credential lines (same stdin rule)."""
import os
import re
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "rotate", "edy-rdp-rotate-rdplogin.sh")
HEADLESS = os.path.join(ROOT, "headless", "edy-rdp-headless-start.sh")
HELPER = "gnome-remote-desktop-handover.service"

# every stub first appends "name args" to $T/argv
STUBS = {
    "ss": '[ -e "$T/busy" ] && echo "0 0 192.0.2.1:3390 192.0.2.2:5555"; exit 0',
    "logger": 'echo "$*" >> "$T/log"',
    "sleep": 'exit 0',
    "grdctl": 'if [ "$3" = set-credentials ]; then cat > "$T/stdin"; [ ! -e "$T/grdctl-fails" ]; fi',
    "loginctl": 'if [ "$1" = list-sessions ]; then cat "$T/sessions" 2>/dev/null; else cat "$T/session.$2"; fi',
    # prints the object paths of $T/objects.<poll number>, else of $T/objects
    "busctl": '''n=$(( $(cat "$T/polls" 2>/dev/null || echo 0) + 1 )); echo $n > "$T/polls"
f="$T/objects.$n"; [ -e "$f" ] && cp "$f" "$T/objects"
printf 'a{oa{sa{sv}}} 9'
for s in $(cat "$T/objects" 2>/dev/null); do
  printf ' "/org/gnome/RemoteDesktop/Rdp/Handovers/session%s" 1 "x" 0' "$s"; done''',
    "runuser": 'u=$2; shift 3; RUNAS=$u exec "$@"',
    "systemctl": '''[ "$1" = --user ] || exit 0
echo "$RUNAS $XDG_RUNTIME_DIR $*" >> "$T/user-calls"
case "$2" in
  is-active) [ ! -e "$T/inactive.$RUNAS" ] ;;
  restart) [ ! -e "$T/restart-fails.$RUNAS" ] ;;
esac''',
}


class Rotate(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.t = d.name
        os.mkdir(self.path("bin"))
        for name, body in STUBS.items():
            self.put("bin/" + name, '#!/bin/bash\necho "%s $*" >> "$T/argv"\n%s\n' % (name, body))
            os.chmod(self.path("bin/" + name), 0o755)
        self.listing = ""

    def path(self, n):
        return os.path.join(self.t, n)

    def put(self, n, text):
        with open(self.path(n), "w") as f:
            f.write(text)

    def get(self, n):
        try:
            with open(self.path(n)) as f:
                return f.read()
        except FileNotFoundError:
            return ""

    def session(self, sid, uid, user, remote="yes", cls="user", typ="wayland", state="active"):
        self.listing += "%s %s %s - 1 user - no -\n" % (sid, uid, user)
        self.put("sessions", self.listing)
        self.put("session." + sid, "User=%s\nName=%s\nRemote=%s\nType=%s\nClass=%s\nState=%s\n"
                 % (uid, user, remote, typ, cls, state))

    def run_script(self, rc=0):
        env = {"PATH": self.path("bin") + ":/usr/bin:/bin", "T": self.t}
        p = subprocess.run(["bash", SCRIPT], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, rc, p.stdout + p.stderr)
        key = self.get("stdin").strip()
        if key:
            self.assertRegex(key, r"^[A-Za-z0-9]{16,20}$")
            for where in (self.get("argv"), self.get("log"), p.stdout, p.stderr):
                self.assertNotIn(key, where)
        return self.get("log")

    def restarted(self):
        return [l.split()[0] for l in self.get("user-calls").splitlines()
                if " restart " in l]

    def test_no_remote_session(self):
        self.session("1", 1000, "alice", remote="no")
        self.session("2", 60587, "gdm-greeter", cls="greeter")
        self.session("3", 1001, "bob", typ="tty")
        self.session("4", 1002, "carol", state="closing")
        self.session("5", 1003, "dave", cls="manager", typ="unspecified")
        log = self.run_script()
        self.assertIn("daemon restarted", log)
        self.assertNotIn("handover:", log)
        self.assertNotIn("busctl", self.get("argv"))
        self.assertEqual(self.get("user-calls"), "")

    def test_one_user(self):
        self.session("10", 1000, "alice")
        self.put("objects", "10")
        log = self.run_script()
        self.assertEqual(self.get("user-calls").splitlines(), [
            "alice /run/user/1000 --user is-active --quiet " + HELPER,
            "alice /run/user/1000 --user restart " + HELPER])
        self.assertIn("alice session 10: restarted", log)
        argv = self.get("argv")
        self.assertIn("grdctl --system rdp set-credentials rdplogin\n", argv)
        self.assertLess(argv.index("systemctl try-restart gnome-remote-desktop.service"),
                        argv.index("busctl "))

    def test_two_users_and_two_sessions_of_one(self):
        self.session("10", 1000, "alice")
        self.session("11", 1000, "alice", state="online")
        self.session("c2", 1001, "bob", typ="x11")
        self.put("objects", "10 11 c2")
        self.run_script()
        self.assertEqual(self.restarted(), ["alice", "bob"])

    def test_object_late(self):
        self.session("10", 1000, "alice")
        self.put("objects.4", "10")
        self.run_script()
        self.assertEqual(self.get("polls").strip(), "4")
        self.assertEqual(self.restarted(), ["alice"])

    def test_object_never_and_prefix_is_not_a_match(self):
        self.session("1", 1001, "bob")
        self.session("10", 1000, "alice")
        self.put("objects", "10")
        log = self.run_script()
        self.assertEqual(self.get("polls").strip(), "20")
        self.assertEqual(self.restarted(), ["alice"])
        self.assertIn("bob session 1: no handover object appeared", log)

    def test_helper_inactive(self):
        self.session("10", 1000, "alice")
        self.put("objects", "10")
        self.put("inactive.alice", "")
        log = self.run_script()
        self.assertEqual(self.restarted(), [])
        self.assertIn("is not active", log)

    def test_one_restart_fails(self):
        self.session("10", 1000, "alice")
        self.session("12", 1001, "bob")
        self.put("objects", "10 12")
        self.put("restart-fails.alice", "")
        log = self.run_script()
        self.assertEqual(self.restarted(), ["alice", "bob"])
        self.assertIn("ERROR: handover: alice session 10: could not restart", log)
        self.assertIn("bob session 12: restarted", log)

    def test_busy_does_nothing(self):
        self.session("10", 1000, "alice")
        self.put("busy", "")
        self.assertIn("deferring", self.run_script())
        for word in ("grdctl", "systemctl", "loginctl", "busctl", "runuser"):
            self.assertNotIn(word, self.get("argv"))

    def test_grdctl_failure_restarts_nothing(self):
        self.session("10", 1000, "alice")
        self.put("grdctl-fails", "")
        log = self.run_script(rc=1)
        self.assertIn("not rotated", log)
        self.assertNotIn("systemctl", self.get("argv"))


class HeadlessCredential(unittest.TestCase):
    """The set-credentials lines of the headless start script, run with a stub runU."""

    def run_lines(self, first_rc):
        with open(HEADLESS) as f:
            src = f.read()
        lines = re.findall(r"^.*set-credentials.*$", src, re.M)
        lines = [l for l in lines if not l.startswith("#")]
        prog = ('runU(){ echo "argv $*"; if [ $# = 5 ]; then echo "stdin $(cat)"; return %d; fi; }\n'
                'user=alice cred=CANARY\nexec 3>&1\n' % first_rc)
        # the script discards grdctl's output; keep it visible here
        prog += "\n".join(l.replace(">/dev/null 2>&1", ">&3") for l in lines)
        return subprocess.run(["bash", "-c", prog], capture_output=True, text=True).stdout.splitlines()

    def test_password_on_stdin(self):
        self.assertEqual(self.run_lines(0),
                         ["argv grdctl --headless rdp set-credentials alice", "stdin CANARY"])

    def test_grdctl_46_falls_back_to_argv(self):
        self.assertEqual(self.run_lines(64)[-1],
                         "argv grdctl --headless rdp set-credentials alice CANARY")


if __name__ == "__main__":
    unittest.main()
