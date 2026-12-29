End-to-end harness of the WebRTC transport (1.26.x), as run during development. NOT part of run_tests.sh: it needs root (through the job runner), Chromium
via playwright-core, a throwaway user (cptest, uid 1005) and creates network namespaces `gwl-ns` (the host) and `gwl-cl` (the client), units `gwl-*` and /run/gwl-test.
Paths inside the scripts point at /tmp/claude-1000/e2e and /tmp/claude-1000/guac-webrtc-local: adjust them. Order: ns2.sh, up.sh, (audio-up.sh), reset.sh, go.sh rtc,
apps.sh, then featjob.sh / clipjob.sh / fbjob.sh / ttljob.sh / squat.sh. Clean up: stop the gwl-* units, `ip netns del gwl-cl gwl-ns`, rm -rf /run/gwl-test /run/gwl-wrtc,
kill the pipewire/wireplumber processes whose XDG_RUNTIME_DIR is /run/gwl-test/rt/1005. No certificate or key is stored here: up.sh expects cert.pem/key.pem (openssl req -x509 ... CN=192.168.71.14).

Jobs added later (each is a root job body: `rj NAME < file`, prefix variables with `echo`):
- `audrun.sh` audio. Selkies' capture has a silence gate: a silent desktop sends NO audio packets (0 bytes, no inbound-rtp audio stat), so a tone must
  play into the session's private sink. `audio-up.sh` stops `gwl-tone` and nothing else in the order above starts it. MODE=after (default) | late | before |
  orphan | none; `none` is the silent control. Expect about 148 KB per 3 s, audioLevel about 0.126.
- `vid.sh` video with all other egress blocked and counted in both namespaces, with captures (NORESOLVE=1 also drops the browser's resolver rule).
- `flood.sh` junk and flood from the client address or another one (SRC, NS sockets, PPS, FSECS) while a new browser connects.
- `brk.sh` restart only the harness broker (E2E_TTL=30 for the permit tests). `ttljob.sh` needs a live session with `apps.sh` running (damage = frames).
