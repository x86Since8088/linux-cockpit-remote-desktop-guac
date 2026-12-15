# SPDX-License-Identifier: BSD-3-Clause
# Tests for reap_greeters(): a connected greeter must never be reaped (I13).
import unittest
from unittest import mock

import edy_rdp_reaper as R

NOW = 100000.0


def entry(state, created, last_seen=None, live=False):
    return {"scenario": "greeter", "state": state, "created": created,
            "last_seen": last_seen if last_seen is not None else created, "live": live}


class ReapGreeters(unittest.TestCase):
    def run_reap(self, sessions, ages, ctl_ok=True):
        """ages: {sid: age}. Returns the set of terminated session ids."""
        killed = []

        def fake_run(cmd, timeout=15):
            if cmd[:2] == ["loginctl", "terminate-session"]:
                killed.append(cmd[2])
            return ""

        resp = {"ok": True, "sessions": sessions} if ctl_ok else None
        with mock.patch.object(R, "_run", fake_run), \
             mock.patch.object(R, "greeter_sessions",
                               lambda: [(s, "60578", "gdm-greeter-2") for s in ages]), \
             mock.patch.object(R, "session_prop",
                               lambda sid, p: "greeter" if p == "Class" else ""), \
             mock.patch.object(R, "session_age_seconds", lambda sid: ages[sid]), \
             mock.patch.object(R, "_control_call", lambda path, req: resp):
            R.reap_greeters(control_path="/x", now=NOW)
        return set(killed)

    def test_connected_greeter_older_than_ttl_is_kept(self):
        # session c8 started 89 s ago, relay conn created 91 s ago and still active
        self.assertEqual(self.run_reap([entry("active", NOW - 91, live=True)], {"c8": 89}), set())

    def test_connecting_and_live_are_kept(self):
        self.assertEqual(self.run_reap([entry("connecting", NOW - 91, live=True)], {"c8": 89}), set())
        self.assertEqual(self.run_reap([entry("disconnected", NOW - 500, NOW - 400, live=True)],
                                       {"c8": 450}), set())

    def test_stale_active_not_live_entry_does_not_protect(self):
        # left over from before a relay restart: state=active, live=False, hours old
        stale = [entry("active", NOW - 21600, NOW - 21000), entry("active", NOW - 9000, NOW - 9000)]
        self.assertEqual(self.run_reap(stale, {"c8": 120}), {"c8"})

    def test_state_fallback_when_live_key_absent(self):
        e = entry("active", NOW - 91)
        del e["live"]
        self.assertEqual(self.run_reap([e], {"c8": 89}), set())

    def test_disconnected_over_ttl_is_reaped(self):
        s = [entry("disconnected", NOW - 300, NOW - 200)]
        self.assertEqual(self.run_reap(s, {"c8": 289}), {"c8"})

    def test_disconnected_within_grace_is_kept(self):
        s = [entry("disconnected", NOW - 100, NOW - 30)]
        self.assertEqual(self.run_reap(s, {"c8": 89}), set())

    def test_never_connected_over_ttl_is_reaped(self):
        self.assertEqual(self.run_reap([], {"c8": 120}), {"c8"})

    def test_young_greeter_never_reaped(self):
        self.assertEqual(self.run_reap([], {"c8": 30}), set())

    def test_older_leftover_reaped_while_newer_connection_active(self):
        # leftover started 600 s ago; the live connection began 90 s ago
        got = self.run_reap([entry("active", NOW - 90, live=True)], {"old": 600, "c8": 88})
        self.assertEqual(got, {"old"})

    def test_control_socket_down_only_hard_cap(self):
        got = self.run_reap([], {"mid": 600, "ancient": R.GREETER_HARD_CAP + 5},
                            ctl_ok=False)
        self.assertEqual(got, {"ancient"})

    def test_seat_owner_never_reaped(self):
        with mock.patch.object(R, "_run", lambda c, timeout=15: ""), \
             mock.patch.object(R, "greeter_sessions", lambda: [("c1", "1", "gdm-greeter")]), \
             mock.patch.object(R, "session_prop", lambda s, p: "seat0" if p == "Seat" else "greeter"), \
             mock.patch.object(R, "session_age_seconds", lambda s: 99999), \
             mock.patch.object(R, "_control_call", lambda p, r: {"ok": True, "sessions": []}):
            self.assertEqual(R.reap_greeters(control_path="/x", now=NOW), 0)


if __name__ == "__main__":
    unittest.main()
