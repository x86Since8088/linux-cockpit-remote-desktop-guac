import sys, json; sys.path.insert(0, "/run/gwl-test")
import edy_rdp_webrtc as W
st = W.ctl_call({"op": "status"}, path="/run/gwl-wrtc/ctl.sock")
if len(sys.argv) > 1: print(next(iter(st["sessions"]), "0")); sys.exit()
for p, v in st["sessions"].items():
    c = {k: n for k, n in v["count"].items() if n}
    print("port", p, "counters", json.dumps(c), "drops", json.dumps(v["drops"]))
