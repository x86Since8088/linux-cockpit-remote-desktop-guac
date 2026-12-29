# usage: flood.py SRC_IP PORT NSOCKETS PPS SECONDS  -> junk datagrams (random, DTLS-like, unsigned and wrongly signed STUN) at the forwarder; prints sent/replies only
import sys, socket, time, os, struct, hmac, hashlib, zlib, select
src, port, n, pps, secs = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4]), float(sys.argv[5])
def stun(signed):
    attrs = struct.pack(">HH", 6, 9) + b"GWLJUNK:x" + b"\0\0\0"
    head = lambda l: struct.pack(">HHI", 1, l, 0x2112A442) + os.urandom(12)
    if not signed: return head(len(attrs)) + attrs
    h = head(len(attrs) + 24); mi = hmac.new(b"wrong-password-wrong-password", h + attrs, hashlib.sha1).digest()
    return h + attrs + struct.pack(">HH", 8, 20) + mi
kinds = [b"GWLJUNK" + os.urandom(100), bytes([22]) + b"GWLJUNK" + os.urandom(60), stun(False), stun(True)]
socks = []
for _ in range(n):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind((src, 0)); s.setblocking(False); socks.append(s)
sent = replies = i = 0; t0 = time.monotonic()
def drain():
    global replies
    r, _, _ = select.select(socks, [], [], 0)
    for s in r:
        try: s.recvfrom(2048); replies += 1
        except OSError: pass
while (t := time.monotonic() - t0) < secs:
    while sent < t * pps:
        try: socks[i % n].sendto(kinds[i % len(kinds)], ("192.168.71.14", port)); sent += 1
        except OSError: pass
        i += 1
    drain(); time.sleep(0.002)
time.sleep(0.5); drain()
print("flood src=%s sockets=%d sent=%d (%.0f/s) replies=%d" % (src, n, sent, sent / secs, replies))
