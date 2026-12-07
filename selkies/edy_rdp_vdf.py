# SPDX-License-Identifier: BSD-3-Clause
#
# edy_rdp_vdf -- a minimal, careful reader and writer of Valve KeyValues text ("VDF"), only as much as Steam's libraryfolders.vdf
# needs: quoted keys and values, nested {} blocks, // comments. Anything else (#base/#include, [$CONDITIONALS], an unterminated
# string, trailing text) is REFUSED with VdfError so the caller leaves the file alone. Duplicate keys are kept in order.
# Comments are dropped on a rewrite, which is why the shim backs the original file up first (docs/SHIMS.md).
import re

MAX_DEPTH = 16
MAX_BYTES = 4 * 1024 * 1024


class VdfError(ValueError):
    pass


_ESC = {"n": "\n", "t": "\t", "\\": "\\", '"': '"'}


def _tokens(text):
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c in " \t\r\n":
            i += 1
        elif c == "/" and text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j + 1
        elif c in "{}":
            yield c
            i += 1
        elif c == '"':
            i += 1
            buf = []
            while True:
                if i >= n:
                    raise VdfError("unterminated string")
                c = text[i]
                if c == '"':
                    i += 1
                    break
                if c == "\\":
                    if i + 1 >= n:
                        raise VdfError("bad escape")
                    e = text[i + 1]
                    buf.append(_ESC.get(e, "\\" + e))
                    i += 2
                else:
                    buf.append(c)
                    i += 1
            yield ("s", "".join(buf))
        else:
            raise VdfError("unexpected character %r at offset %d" % (c, i))


def parse(text):
    """A list of (key, value) pairs; value is a str or a nested list of pairs."""
    if len(text) > MAX_BYTES:
        raise VdfError("too large")
    toks = list(_tokens(text))
    pos = [0]

    def block(depth, top):
        if depth > MAX_DEPTH:
            raise VdfError("nested too deeply")
        out = []
        while pos[0] < len(toks):
            t = toks[pos[0]]
            if t == "}":
                if top:
                    raise VdfError("unbalanced }")
                pos[0] += 1
                return out
            if not isinstance(t, tuple):
                raise VdfError("expected a key")
            key = t[1]
            pos[0] += 1
            if pos[0] >= len(toks):
                raise VdfError("key without a value")
            v = toks[pos[0]]
            if v == "{":
                pos[0] += 1
                out.append((key, block(depth + 1, False)))
            elif isinstance(v, tuple):
                pos[0] += 1
                out.append((key, v[1]))
            else:
                raise VdfError("key without a value")
        if not top:
            raise VdfError("unterminated block")
        return out
    return block(0, True)


def _q(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\t", "\\t") + '"'


def dumps(pairs, depth=0):
    """Steam's own layout: tab indentation, key and value separated by two tabs, blocks as `key` / `{` ... `}`."""
    out = []
    ind = "\t" * depth
    for k, v in pairs:
        if isinstance(v, list):
            out.append("%s%s\n%s{\n%s%s}\n" % (ind, _q(k), ind, dumps(v, depth + 1), ind))
        else:
            out.append("%s%s\t\t%s\n" % (ind, _q(k), _q(v)))
    return "".join(out)


def get(pairs, key):
    for k, v in pairs:
        if k == key:
            return v
    return None


def library_paths(doc):
    """The folder paths registered in a parsed libraryfolders.vdf."""
    root = get(doc, "libraryfolders")
    out = []
    if isinstance(root, list):
        for k, v in root:
            if isinstance(v, list) and isinstance(get(v, "path"), str):
                out.append(get(v, "path"))
    return out


def add_library(doc, path, label=""):
    """(doc, changed): `path` registered once under the next free numeric index. The document is modified in place."""
    if not isinstance(path, str) or not path.startswith("/") or len(path) > 1024 or any(c in path for c in '"\\\0\r\n\t'):
        raise VdfError("not a plain absolute path")
    root = get(doc, "libraryfolders")
    if not isinstance(root, list):
        raise VdfError("no libraryfolders block")
    if path in library_paths(doc):
        return doc, False
    used = [int(k) for k, v in root if k.isdigit() and isinstance(v, list)]
    idx = str(max(used) + 1 if used else 0)
    root.append((idx, [("path", path), ("label", label), ("contentid", "0"), ("totalsize", "0"), ("apps", [])]))
    return doc, True
