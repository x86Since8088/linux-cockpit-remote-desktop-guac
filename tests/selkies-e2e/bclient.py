import socket, struct, json, sys
def call(req, path='/run/edy-rdp/selkies.sock'):
    s = socket.socket(socket.AF_UNIX); s.connect(path); s.settimeout(120)
    j = json.dumps(req).encode(); s.sendall(struct.pack('>IB', len(j)+1, 0) + j)
    n, = struct.unpack('>I', s.recv(4)); b = b''
    while len(b) < n: b += s.recv(n-len(b))
    return json.loads(b[1:])
if __name__ == '__main__':
    print(json.dumps(call(json.loads(sys.argv[1]))))
