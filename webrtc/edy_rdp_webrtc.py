# SPDX-License-Identifier: BSD-3-Clause
"""Shared pieces of the opt-in WebRTC transport of the Selkies desktop (docs/SELKIES.md, "WebRTC transport").

Used by two programs: the unprivileged UDP forwarder (edy-rdp-webrtc-fwd, this directory) and the root Selkies broker. Nothing here
opens a socket except `ctl_call`, and nothing here logs a secret. What is in it:

  * the constants every part must agree on (the host-only address and interface, the UDP port range); tests/webrtc_test.py checks
    them against the nft file, the unit files and the sysctl reservation, so there is ONE place a number is written;
  * a strict STUN Binding-request parser and the MESSAGE-INTEGRITY check (RFC 8489, with the ICE short-term credential of RFC 8445);
  * the validators for what the broker may register (ports, addresses, ICE ufrag and password);
  * the control-socket client the broker uses to talk to the forwarder.
"""
import binascii
import hashlib
import hmac
import ipaddress
import json
import socket
import struct

# ---- one place for the numbers -------------------------------------------------------------------------------------------------
INTERNAL_ADDR = "10.251.79.1"          # host-only address on the dummy interface: Selkies' only ICE address, reachable by nothing off-box
INTERNAL_IFACE = "edywrtc0"            # the dummy interface that carries it
PORT_MIN = 34900                       # UDP ports of the sessions: one per WebRTC desktop, the Selkies mux port AND the public port
PORT_MAX = 34963                       # (64 sessions; inside the TCP-only Wayland VNC range 34000-34999 that the sysctl drop-in already reserves)
CTL_NAME = "ctl.sock"                  # in the forwarder's RuntimeDirectory
RUNTIME_DIR = "/run/edy-rdp-webrtc"
CTL_SOCKET = RUNTIME_DIR + "/" + CTL_NAME
FWD_UNIT = "edy-rdp-webrtc-fwd.service"
NET_UNIT = "edy-rdp-webrtc-net.service"
NFT_TABLE = "edy_rdp_webrtc"
# the networks a client may be in (RFC 1918 + carrier-grade NAT, which tailscale and most VPN pools use); the .env can narrow, never widen past a private range
DEFAULT_CLIENT_NETS = "10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,100.64.0.0/10"

# ---- STUN ----------------------------------------------------------------------------------------------------------------------
MAGIC = 0x2112A442
BINDING_REQUEST = 0x0001
BINDING_SUCCESS = 0x0101
ATTR_USERNAME = 0x0006
ATTR_MESSAGE_INTEGRITY = 0x0008
ATTR_FINGERPRINT = 0x8028
MAX_STUN = 576                          # an ICE check is ~100 bytes; anything bigger is not one
MAX_ATTRS = 12
MAX_USERNAME = 128
FINGERPRINT_XOR = 0x5354554E


class StunError(Exception):
    """A datagram that is not an acceptable Binding request. `reason` is a short fixed word used as a counter name, never data."""

    def __init__(self, reason):
        Exception.__init__(self, reason)
        self.reason = reason


def parse_stun(data):
    """Strictly parse a STUN message. Returns (msg_type, txid, attrs) with attrs a list of (type, value_offset, value_length).
    Raises StunError for everything that is not a well-formed message: short, long, bad leading bits, bad cookie, a length that is not
    a multiple of four or does not match the datagram, an attribute that overruns, too many attributes."""
    n = len(data)
    if n < 20:
        raise StunError("short")
    if n > MAX_STUN:
        raise StunError("oversize")
    if data[0] & 0xC0:
        raise StunError("not-stun")
    mtype, mlen, cookie = struct.unpack(">HHI", data[:8])
    if cookie != MAGIC:
        raise StunError("not-stun")
    if mlen % 4 or 20 + mlen != n:
        raise StunError("bad-length")
    attrs = []
    i = 20
    while i < n:
        if i + 4 > n:
            raise StunError("truncated-attr")
        t, ln = struct.unpack(">HH", data[i:i + 4])
        end = i + 4 + ln
        if end > n:
            raise StunError("truncated-attr")
        attrs.append((t, i + 4, ln))
        if len(attrs) > MAX_ATTRS:
            raise StunError("too-many-attrs")
        i = i + 4 + ((ln + 3) & ~3)
        if i > n:
            raise StunError("truncated-attr")
    return mtype, bytes(data[8:20]), attrs


def mi_key_ok(data, mi_off, password):
    """True if the MESSAGE-INTEGRITY whose value starts at `mi_off` is the HMAC-SHA1 of the message up to it, keyed with `password`
    (bytes), computed with the header length counting the attribute (and nothing after it), compared in constant time."""
    body = bytearray(data[:mi_off - 4])
    body[2:4] = struct.pack(">H", mi_off - 4 + 24 - 20)
    want = hmac.digest(password, body, hashlib.sha1)            # one-shot: cheaper, and this runs for every check of a flood
    return hmac.compare_digest(want, bytes(data[mi_off:mi_off + 20]))


def check_binding_request(data, lookup):
    """Decide whether `data` may open a flow. `lookup(ufrag) -> password bytes | None` is the session's registered credentials.
    Returns (ufrag, txid) on success; raises StunError(reason) otherwise. Order matters for cost: the cheap structural checks first,
    the HMAC last, and a wrong password is never told apart from an unknown ufrag by anything the sender can observe (nothing is sent)."""
    mtype, txid, attrs = parse_stun(data)
    if mtype != BINDING_REQUEST:
        raise StunError("not-request")
    user = mi = fp = None
    mi_index = None
    for idx, (t, off, ln) in enumerate(attrs):
        if t == ATTR_USERNAME:
            if user is not None:
                raise StunError("dup-attr")
            user = (off, ln)
        elif t == ATTR_MESSAGE_INTEGRITY:
            if mi is not None:
                raise StunError("dup-attr")
            if ln != 20:
                raise StunError("bad-mi")
            mi, mi_index = off, idx
        elif t == ATTR_FINGERPRINT:
            if fp is not None:
                raise StunError("dup-attr")
            if ln != 4 or idx != len(attrs) - 1:
                raise StunError("bad-fingerprint")
            fp = off
    if user is None:
        raise StunError("no-username")
    if mi is None:
        raise StunError("no-mi")
    # after MESSAGE-INTEGRITY only a FINGERPRINT may follow
    for t, _off, _ln in attrs[mi_index + 1:]:
        if t != ATTR_FINGERPRINT:
            raise StunError("attr-after-mi")
    if user[1] < 3 or user[1] > MAX_USERNAME:
        raise StunError("bad-username")
    raw = bytes(data[user[0]:user[0] + user[1]])
    try:
        name = raw.decode("ascii")
    except UnicodeDecodeError:
        raise StunError("bad-username")
    server_ufrag, sep, _client = name.partition(":")
    if not sep or not valid_ufrag(server_ufrag):
        raise StunError("bad-username")
    if fp is not None:
        # the FINGERPRINT covers everything before it, with the header length counting it
        body = bytearray(data[:fp - 4])
        body[2:4] = struct.pack(">H", fp - 4 + 8 - 20)
        if (binascii.crc32(bytes(body)) & 0xFFFFFFFF) ^ FINGERPRINT_XOR != struct.unpack(">I", data[fp:fp + 4])[0]:
            raise StunError("bad-fingerprint")
    pw = lookup(server_ufrag)
    if pw is None:
        raise StunError("unknown-ufrag")
    if not mi_key_ok(data, mi, pw):
        raise StunError("bad-mi")
    return server_ufrag, txid


def check_binding_response(data, pwds):
    """A Binding SUCCESS response arriving from the client on a known flow: the answer to a check Selkies sent (a server may still send them under ICE-lite). It carries
    no USERNAME; its MESSAGE-INTEGRITY is keyed with the password of the side that ANSWERED, the browser's own ice-pwd (from the SDP answer the broker relayed),
    so it is verified against the client passwords registered for the port. Raises StunError(reason); returns the password that verified."""
    mtype, txid, attrs = parse_stun(data)
    if mtype != BINDING_SUCCESS:
        raise StunError("not-response")
    mi = fp = None
    for idx, (t, off, ln) in enumerate(attrs):
        if t == ATTR_MESSAGE_INTEGRITY:
            if mi is not None or ln != 20:
                raise StunError("bad-mi")
            mi, mi_idx = off, idx
        elif t == ATTR_FINGERPRINT:
            if fp is not None or ln != 4 or idx != len(attrs) - 1:
                raise StunError("bad-fingerprint")
            fp = off
    if mi is None:
        raise StunError("no-mi")
    if any(t != ATTR_FINGERPRINT for t, _o, _l in attrs[mi_idx + 1:]):
        raise StunError("attr-after-mi")
    if fp is not None:
        body = bytearray(data[:fp - 4])
        body[2:4] = struct.pack(">H", fp - 4 + 8 - 20)
        if (binascii.crc32(bytes(body)) & 0xFFFFFFFF) ^ FINGERPRINT_XOR != struct.unpack(">I", data[fp:fp + 4])[0]:
            raise StunError("bad-fingerprint")
    for p in pwds:
        if mi_key_ok(data, mi, p):
            return p
    raise StunError("bad-mi")


# ---- validators ----------------------------------------------------------------------------------------------------------------
_UFRAG_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/")


def valid_ufrag(s):
    """An ICE username fragment as Pion and browsers write them: 4 to 256 characters of base64 alphabet (RFC 8839 ice-char)."""
    return isinstance(s, str) and 4 <= len(s) <= 256 and all(c in _UFRAG_CHARS for c in s)


def valid_pwd(s):
    """An ICE password: 22 to 256 characters of the same alphabet."""
    return isinstance(s, str) and 22 <= len(s) <= 256 and all(c in _UFRAG_CHARS for c in s)


def valid_port(p):
    return isinstance(p, int) and not isinstance(p, bool) and PORT_MIN <= p <= PORT_MAX


def ipv4(s):
    """A dotted-quad string as an IPv4Address, or None. ::ffff:a.b.c.d is accepted (Cockpit reports clients that way)."""
    if not isinstance(s, str) or len(s) > 64:
        return None
    try:
        a = ipaddress.ip_address(s.strip())
    except ValueError:
        return None
    if isinstance(a, ipaddress.IPv6Address):
        a = a.ipv4_mapped
        if a is None:
            return None
    return a


def parse_nets(spec):
    """'a/b,c/d' -> list of IPv4Network, or None when anything in it is not a private/CGNAT network (never a public one)."""
    out = []
    for part in str(spec or "").replace(" ", "").split(","):
        if not part:
            continue
        try:
            net = ipaddress.ip_network(part, strict=False)
        except ValueError:
            return None
        if net.version != 4 or not (net.is_private or net.subnet_of(ipaddress.ip_network("100.64.0.0/10"))) \
                or net.prefixlen < 8 or net.is_loopback or net.is_unspecified:
            return None
        out.append(net)
    return out


def parse_addrs(spec):
    """'a,b,c' -> list of IPv4 address strings (each a unicast address, not loopback, not the internal address), or None on any bad entry."""
    out = []
    for part in str(spec or "").replace(" ", "").split(","):
        if not part:
            continue
        a = ipv4(part)
        if a is None or str(a) != part or a.is_loopback or a.is_unspecified or a.is_multicast or a.is_link_local or str(a) == INTERNAL_ADDR:
            return None
        if part not in out:
            out.append(part)
    return out


# ---- the control socket (the broker is the only client) ------------------------------------------------------------------------
def ctl_call(obj, path=CTL_SOCKET, timeout=5.0):
    """One request/response on the forwarder's control socket: a JSON line each way. Raises OSError / ValueError; never logs."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.settimeout(timeout)
        s.connect(path)
        s.sendall(json.dumps(obj, separators=(",", ":")).encode() + b"\n")
        buf = b""
        while b"\n" not in buf:
            c = s.recv(4096)
            if not c:
                break
            buf += c
            if len(buf) > 65536:
                raise ValueError("control reply too long")
        out = json.loads(buf.split(b"\n", 1)[0] or b"null")
        if not isinstance(out, dict):
            raise ValueError("bad control reply")
        return out
    finally:
        s.close()
