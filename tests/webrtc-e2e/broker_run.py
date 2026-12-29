#!/usr/bin/env python3
"""E2E harness broker: the REAL broker, start helper, planner and forwarder client; substitutions: the desktop unit runs inside the host netns as a transient
unit (a user unit cannot join one), the Cockpit-login lookup is fixed (no Cockpit login exists for the throwaway user), /proc/net/udp is read from the host netns."""
import os, subprocess, sys, socket, logging
P = "/run/gwl-test/payload"
sys.path.insert(0, P + "/selkies"); sys.path.insert(0, P + "/webrtc")
import edy_rdp_selkies_broker as B, edy_rdp_webrtc as W, edy_rdp_webrtc_plan as WP
SEC = "/run/gwl-test/secret"; RT = "/run/gwl-test/rt"; CTL = "/run/gwl-wrtc/ctl.sock"; NS = "gwl-ns"; CLIENT = "192.168.71.1"
os.environ.update(EDY_RDP_SELKIES_SECRET_DIR=SEC, EDY_RDP_SELKIES_RUNTIME_ROOT=RT, EDY_RDP_SELKIES_AUDIO=os.environ.get("E2E_AUDIO", "off"))
class E2EPlanner(WP.Planner):
    def client_of(self, uid, pid): return CLIENT, None
class NsSystemd(B.Systemd):
    def _ensure_manager(self, uid): return True
    def release_manager(self, uid): pass
    def _user_ctl(self, uid, *args, timeout=60):
        a = list(args)
        if a[0] in ("set-property", "reset-failed"): return subprocess.CompletedProcess(a, 0, "", "")
        unit = "gwl-sel-%d" % uid
        if a[0] == "start":
            env = ["-E", "XDG_RUNTIME_DIR=%s/%d" % (RT, uid), "-E", "EDY_RDP_SELKIES_RUNTIME_ROOT=" + RT, "-E", "EDY_RDP_SELKIES_AUDIO=" + os.environ["EDY_RDP_SELKIES_AUDIO"],
                   "-E", "EDY_RDP_SELKIES_SECRET_DIR=" + SEC, "-E", "HOME=/run/gwl-test/home", "-E", "PATH=/usr/local/bin:/usr/bin:/bin", "-E", "EDY_RDP_SELKIES_X11_WAIT=20"]
            if os.path.exists("/run/gwl-test/pulse-server"): env += ["-E", "PULSE_SERVER=" + open("/run/gwl-test/pulse-server").read().strip()]
            cmd = ["systemd-run", "--unit=" + unit, "--collect", "--quiet", "-p", "KillMode=control-group", "-p", "TimeoutStopSec=15", "-p", "MemoryMax=8G", "-p", "CPUQuota=300%",
                   "-p", "TasksMax=4096", "-p", "EnvironmentFile=%s/%d.env" % (SEC, uid), "-p", "Nice=5"] + env + \
                  ["/usr/sbin/ip", "netns", "exec", NS, "/usr/sbin/runuser", "-u", "cptest", "--", P + "/selkies/edy-rdp-selkies-start", "run", str(uid)]
            return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if a[0] == "stop": return subprocess.run(["systemctl", "stop", unit], capture_output=True, text=True, timeout=timeout)
        return subprocess.CompletedProcess(a, 0, "", "")
def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    cfg = B.Config.from_env({"EDY_RDP_WEBRTC_LISTEN_ADDRS": "192.168.71.14"})
    mainpid = int(subprocess.check_output(["systemctl", "show", "-p", "MainPID", "--value", "gwl-bus"]).split()[0])
    cfg.webrtc = E2EPlanner(["192.168.71.14"], W.parse_nets(W.DEFAULT_CLIENT_NETS), ctl=lambda o, **kw: W.ctl_call(o, path=CTL), proc="/proc/%d" % mainpid)
    cfg.wr_ttl = float(os.environ.get("E2E_TTL", "3600"))
    cfg.secret_dir, cfg.secret_uid, cfg.sock_dir = SEC, 0, RT
    cfg.start_helper = P + "/selkies/edy-rdp-selkies-start"; cfg.sessions_file = "/run/gwl-test/sessions.json"; cfg.web_dir = P + "/selkies-web"
    cfg.state_dir = "/run/gwl-test/state"; cfg.linger_dir = "/run/gwl-test/linger"; os.makedirs(cfg.state_dir, exist_ok=True)
    cfg.companions_file = "/run/gwl-test/none"; cfg.companions_disabled_file = "/run/gwl-test/none2"
    cfg.idle_ttl = 3600.0; cfg.idle_ttls = {"login": 3600.0, "companion": 3600.0}; cfg.start_timeout = 90.0; cfg.start_interval = 0.5
    cfg.broker_socket = "/run/gwl-test/broker.sock"; cfg.catalog_dir = "/run/gwl-test/apps.d"
    broker = B.Broker(cfg, sysd=NsSystemd(cfg)); broker.restore()
    path = cfg.broker_socket
    if os.path.exists(path): os.unlink(path)
    s = socket.socket(socket.AF_UNIX); s.bind(path); os.chmod(path, 0o666); s.listen(64)
    print("harness broker up", flush=True)
    B.Server(broker, s).serve_forever()
main()
