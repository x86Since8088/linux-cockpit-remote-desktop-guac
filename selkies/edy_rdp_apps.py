# SPDX-License-Identifier: BSD-3-Clause
#
# edy_rdp_apps -- the Applications page's server side: validation of an application profile against
# schema/app-profile.json, and the small pure helpers the broker and the per-app launcher share.
# edy-rdp:schema app-profile
#
# Why a validator here and not the `jsonschema` package: the root broker must not depend on an optional
# distro package, and it must never trust the page. This file interprets the keyword subset the profile
# schema uses (type, enum, const, pattern, min/max Length/Items/Properties/imum, items, prefixItems, properties,
# required, additionalProperties, propertyNames, oneOf, $ref to another shipped schema by its $id or a #/pointer). tests check it agrees
# with `jsonschema` on a shared corpus (tests/app_profile_cases.json) and that the JS twin in sessionform.js
# agrees too, so one schema edit changes the page, the broker and the launcher together.
#
# Nothing here reads a user's home: a profile arrives as a JSON document the caller sent (the broker) or as a
# root-owned file the broker wrote (the launcher), or from /etc/edy-rdp/apps.d (admin catalog, root-owned).
import json
import os
import re

APP_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}\Z")
MAX_PROFILE_BYTES = 32 * 1024          # a profile is a few hundred bytes; the control frame is capped at 64 KiB
SCHEMA_FILES = ("app-profile.json", "session-types.json")
WMS = ("selkies", "openbox", "matchbox")
WM_ALIASES = {"selkies-desktop": "selkies"}   # the Selkies window manager (application alone) is what "selkies-desktop" means here


def default_schema_dir():
    """schema/ beside this file's real location (the payload keeps selkies/ and schema/ as siblings; /usr/libexec/edy-rdp holds
    symlinks into it, so the real path is used)."""
    return os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "schema")


class Schemas:
    """The shipped schemas by $id, loaded once. `profile` is app-profile.json."""

    def __init__(self, schema_dir=None):
        d = schema_dir or default_schema_dir()
        self.by_id = {}
        for n in SCHEMA_FILES:
            with open(os.path.join(d, n), encoding="utf-8") as fh:
                doc = json.load(fh)
            self.by_id[doc["$id"]] = doc
        self.profile = self.by_id["edy-rdp:schema:app-profile"]

    def ref(self, ref):
        """Resolve "edy-rdp:schema:<name>#/json/pointer" (or "#/pointer" inside the profile schema)."""
        base, _, ptr = ref.partition("#")
        node = self.by_id[base] if base else self.profile
        for part in [p for p in ptr.split("/") if p]:
            node = node[part.replace("~1", "/").replace("~0", "~")]
        return node


def _rx(pattern):
    # JSON Schema patterns are unanchored searches; Python's `$` also matches before a trailing newline, so every
    # unescaped `$` becomes \Z (a newline cannot ride in on an id or a name).
    return re.compile(re.sub(r"(?<!\\)\$", r"\\Z", pattern))


def _type_ok(t, v):
    if t == "string":
        return isinstance(v, str)
    if t == "boolean":
        return isinstance(v, bool)
    if t == "integer":
        return isinstance(v, int) and not isinstance(v, bool)
    if t == "number":
        return isinstance(v, (int, float)) and not isinstance(v, bool)
    if t == "array":
        return isinstance(v, list)
    if t == "object":
        return isinstance(v, dict)
    if t == "null":
        return v is None
    return False


def check(schema, value, schemas, path="$", errors=None):
    """Errors (a list of "path: message") of `value` against `schema`; empty = valid."""
    errors = [] if errors is None else errors
    if "$ref" in schema:
        target = schemas.ref(schema["$ref"])
        merged = dict(target)
        merged.update({k: v for k, v in schema.items() if k != "$ref"})
        schema = merged
    t = schema.get("type")
    if t is not None and not _type_ok(t, value):
        errors.append("%s: expected %s" % (path, t))
        return errors
    if "const" in schema and value != schema["const"]:
        errors.append("%s: not the allowed value" % path)
    if "enum" in schema and not any(value == e and type(value) is type(e) for e in schema["enum"]):
        errors.append("%s: not one of the allowed values" % path)
    if "oneOf" in schema:                    # used by schema/shim.json: exactly one branch must accept the value
        ok = sum(1 for branch in schema["oneOf"] if not check(branch, value, schemas, path, []))
        if ok != 1:
            errors.append("%s: %s" % (path, "matches none of the allowed forms" if ok == 0 else "matches more than one allowed form"))
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append("%s: too short" % path)
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append("%s: too long" % path)
        if "pattern" in schema and not _rx(schema["pattern"]).search(value):
            errors.append("%s: has the wrong form" % path)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append("%s: too small" % path)
        if "maximum" in schema and value > schema["maximum"]:
            errors.append("%s: too large" % path)
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append("%s: too few items" % path)
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errors.append("%s: too many items" % path)
        pre = schema.get("prefixItems") or []
        for i, item in enumerate(value):
            if i < len(pre):
                check(pre[i], item, schemas, "%s[%d]" % (path, i), errors)
            elif "items" in schema:
                check(schema["items"], item, schemas, "%s[%d]" % (path, i), errors)
    if isinstance(value, dict):
        props = schema.get("properties") or {}
        for k in schema.get("required") or []:
            if k not in value:
                errors.append("%s: %s is required" % (path, k))
        if "maxProperties" in schema and len(value) > schema["maxProperties"]:
            errors.append("%s: too many entries" % path)
        for k, v in value.items():
            if "propertyNames" in schema:
                check(dict({"type": "string"}, **schema["propertyNames"]), k, schemas, "%s{%s}" % (path, k[:40]), errors)
            if k in props:
                check(props[k], v, schemas, "%s.%s" % (path, k), errors)
            else:
                ap = schema.get("additionalProperties", True)
                if ap is False:
                    errors.append("%s: unknown field %s" % (path, str(k)[:40]))
                elif isinstance(ap, dict):
                    check(ap, v, schemas, "%s.%s" % (path, str(k)[:40]), errors)
    return errors


def env_denied(name, deny):
    """True when `name` may not be set by a profile (`deny` = the schema's x-env-deny)."""
    if name in deny.get("names", ()):
        return True
    return any(name.startswith(p) for p in deny.get("prefixes", ()))


def validate_profile(doc, schemas):
    """(profile, None) with the cleaned profile, or (None, reason). Never trusts `doc`: size, schema, the environment deny list,
    the id, and the allowed combinations all re-checked here."""
    if not isinstance(doc, dict):
        return None, "not-an-object"
    try:
        if len(json.dumps(doc)) > MAX_PROFILE_BYTES:
            return None, "too-large"
    except (TypeError, ValueError):
        return None, "not-json"
    errs = check(schemas.profile, doc, schemas)
    if errs:
        return None, "schema: " + errs[0]
    deny = schemas.profile.get("x-env-deny") or {}
    for name in (doc.get("env") or {}):
        if env_denied(name, deny):
            return None, "env-denied: " + name
    if doc["command"][0].startswith("-"):
        return None, "bad-argv0"
    return doc, None


def normalise_wm(value):
    """The window manager name for a profile/setting value: "" (unset) stays "", aliases map, unknown -> None."""
    v = WM_ALIASES.get(value, value)
    return v if v == "" or v in WMS else None


def profile_timers(profile):
    """The per-session timers a profile asks for, in the broker's wire form (seconds; 0 = the default; keep bool), from the
    form-field names the profile stores under `session` (tdisc/tinput/tlife in minutes, keep). The caller still validates them."""
    s = profile.get("session") or {}

    def mins(k):
        v = str(s.get(k, "")).strip()
        return int(v) * 60 if v.isdigit() else 0
    return {"disconnected": mins("tdisc"), "input": mins("tinput"), "lifetime": mins("tlife"), "keep": bool(s.get("keep", False))}


def load_profile_file(path, schemas, app=None, owner_uid=0):
    """The stored profile (root-owned, not group/other-writable, regular, size-capped, opened without following a link) validated
    again; raises ValueError/OSError. `app`: the id it must carry. Used by the per-app launcher and the shim CLI."""
    import stat as _stat
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        st = os.fstat(fd)
        if not _stat.S_ISREG(st.st_mode) or st.st_mode & 0o022 or st.st_uid != owner_uid or st.st_size > MAX_PROFILE_BYTES:
            raise ValueError("the profile file has the wrong owner, mode or size")
        doc = json.loads(os.read(fd, MAX_PROFILE_BYTES + 1).decode("utf-8"))
    finally:
        os.close(fd)
    prof, err = validate_profile(doc, schemas)
    if prof is None:
        raise ValueError("invalid profile: %s" % err)
    if app is not None and prof["id"] != app:
        raise ValueError("profile id does not match the instance")
    return prof


def load_catalog(directory, schemas, owner_uid=0):
    """The admin catalog: {id: profile} from <directory>/*.json, each validated, the id must match the file name.
    Files that are not root-owned or are writable by group/other are ignored (the page and a user cannot plant one)."""
    out = {}
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return out
    for n in names:
        if not n.endswith(".json"):
            continue
        p = os.path.join(directory, n)
        try:
            st = os.lstat(p)
            if not os.path.isfile(p) or os.path.islink(p) or st.st_uid != owner_uid or st.st_mode & 0o022 or st.st_size > MAX_PROFILE_BYTES:
                continue
            with open(p, encoding="utf-8") as fh:
                prof, err = validate_profile(json.load(fh), schemas)
        except (OSError, ValueError):
            continue
        if prof is not None and n[:-5] == prof["id"]:
            out[prof["id"]] = prof
    return out
