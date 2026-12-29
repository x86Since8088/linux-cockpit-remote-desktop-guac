import socket, struct, json, sys
def call(req, path="/run/gwl-test/broker.sock"):
    s = socket.socket(socket.AF_UNIX); s.connect(path); p = json.dumps(req).encode(); s.sendall(struct.pack(">IB", len(p) + 1, 0) + p)
    n = struct.unpack(">IB", s.recv(5))[0]; buf = b""
    while len(buf) < n - 1: buf += s.recv(65536)
    return json.loads(buf)
if __name__ == "__main__": print(json.dumps(call(json.loads(sys.argv[1])))[:600])
