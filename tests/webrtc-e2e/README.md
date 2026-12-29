End-to-end harness of the WebRTC transport (1.26.x), as run during development. NOT part of run_tests.sh: it needs root (through the job runner), Chromium
via playwright-core, a throwaway user (cptest, uid 1005) and creates network namespaces `gwl-ns` (the host) and `gwl-cl` (the client), units `gwl-*` and /run/gwl-test.
Paths inside the scripts point at /tmp/claude-1000/e2e and /tmp/claude-1000/guac-webrtc-local: adjust them. Order: ns2.sh, up.sh, (audio-up.sh), reset.sh, go.sh rtc,
apps.sh, then featjob.sh / clipjob.sh / fbjob.sh / ttljob.sh / squat.sh. Clean up: stop the gwl-* units, `ip netns del gwl-cl gwl-ns`, rm -rf /run/gwl-test /run/gwl-wrtc,
kill the pipewire/wireplumber processes whose XDG_RUNTIME_DIR is /run/gwl-test/rt/1005. No certificate or key is stored here: up.sh expects cert.pem/key.pem (openssl req -x509 ... CN=192.168.71.14).
