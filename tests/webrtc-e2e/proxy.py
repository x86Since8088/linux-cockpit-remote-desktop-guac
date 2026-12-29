#!/usr/bin/env python3
import asyncio, base64, hashlib, json, mimetypes, os, struct, sys, ssl
REPO = "/run/gwl-test/payload"; HARN = "/run/gwl-test/web"; BROKER = "/run/gwl-test/broker.sock"; GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
CSP = json.load(open(REPO + "/selkies-web/manifest.json"))["content-security-policy"]
ROUTES = {"/page.html": HARN + "/page.html", "/selkies-client.js": REPO + "/selkies-client.js", "/selkies-ui.js": REPO + "/selkies-ui.js", "/sessionform.js": REPO + "/sessionform.js", "/schema/session-types.json": REPO + "/schema/session-types.json"}
def resp(code, body=b"", ct="text/plain", extra=()):
    h = ["HTTP/1.1 %d X" % code, "Content-Type: " + ct, "Content-Length: %d" % len(body), "Cache-Control: no-store", "Connection: close"] + list(extra)
    return ("\r\n".join(h) + "\r\n\r\n").encode() + body
async def ws_pipe(r, w, key):
    acc = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
    w.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: %s\r\n\r\n" % acc).encode()); await w.drain()
    ur, uw = await asyncio.open_unix_connection(BROKER)
    async def up():
        try:
            while True:
                h = await r.readexactly(2); op = h[0] & 15; n = h[1] & 127; masked = h[1] & 128
                if n == 126: n = struct.unpack(">H", await r.readexactly(2))[0]
                elif n == 127: n = struct.unpack(">Q", await r.readexactly(8))[0]
                m = await r.readexactly(4) if masked else b""
                d = bytearray(await r.readexactly(n))
                if masked:
                    for i in range(n): d[i] ^= m[i % 4]
                if op == 8: break
                if op in (1, 2): uw.write(bytes(d)); await uw.drain()
        except Exception: pass
        finally:
            try: uw.close()
            except Exception: pass
    async def down():
        try:
            while True:
                d = await ur.read(65536)
                if not d: break
                n = len(d); hd = bytes([0x82]) + (bytes([n]) if n < 126 else b"\x7e" + struct.pack(">H", n) if n < 65536 else b"\x7f" + struct.pack(">Q", n))
                w.write(hd + d); await w.drain()
        except Exception: pass
        finally:
            try: w.write(b"\x88\x00"); await w.drain(); w.close()
            except Exception: pass
    await asyncio.gather(up(), down())
async def handle(r, w):
    try:
        head = await r.readuntil(b"\r\n\r\n"); path = head.split(b"\r\n")[0].decode().split(" ")[1].split("?")[0]
        hd = {k.lower(): v for k, v in (x.split(": ", 1) for x in head.decode().split("\r\n")[1:] if ": " in x)}
        if path == "/broker" and "sec-websocket-key" in hd: await ws_pipe(r, w, hd["sec-websocket-key"]); return
        fp = ROUTES.get(path)
        if path.startswith("/guac-rdp-selkies/"):
            fp = os.path.realpath(os.path.join(REPO, "selkies-web", path[len("/guac-rdp-selkies/"):] or "index.html"))
            if not fp.startswith(REPO + "/selkies-web/"): fp = None
        if not fp or not os.path.isfile(fp): w.write(resp(404)); await w.drain(); w.close(); return
        body = open(fp, "rb").read(); ct = mimetypes.guess_type(fp)[0] or "application/octet-stream"
        extra = ["Content-Security-Policy: " + CSP, "Cross-Origin-Resource-Policy: same-origin"] if path == "/guac-rdp-selkies/index.html" else []
        w.write(resp(200, body, ct, extra)); await w.drain(); w.close()
    except Exception:
        try: w.close()
        except Exception: pass
async def main():
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); ctx.load_cert_chain('/run/gwl-test/cert.pem', '/run/gwl-test/key.pem')
    s = await asyncio.start_server(handle, sys.argv[1], int(sys.argv[2]), ssl=ctx); print("proxy up", flush=True)
    async with s: await s.serve_forever()
asyncio.run(main())
