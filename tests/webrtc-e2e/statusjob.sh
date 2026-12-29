ip netns exec gwl-ns python3 - <<'PY'
import sys, json; sys.path.insert(0, "/run/gwl-test")
import edy_rdp_webrtc as W
st = W.ctl_call({"op": "status"}, path="/run/gwl-wrtc/ctl.sock")
for p, v in st["sessions"].items():
    c = {k: n for k, n in v["count"].items() if n}
    print("port", p, "counters", json.dumps(c), "drops", json.dumps(v["drops"]), "stun_other", json.dumps(v["stun_other"]))
PY
