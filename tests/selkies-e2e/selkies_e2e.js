// SPDX-License-Identifier: BSD-3-Clause
// Container end-to-end for "Streaming: Selkies" (see run-container-e2e.sh, which builds the
// throwaway container, deploys with --with-selkies and calls this). Playwright drives a real
// Cockpit login as an ordinary user, the Session modal, a real Selkies desktop, and attacks the
// broker as a second user. Exit code 0 only if every check passes.
//
//   env: CONTAINER (default guacsel-e2e)  PORT (19888)  OUT (screenshot dir)  PW_MODULE (playwright path)
"use strict";
const { execFileSync } = require("child_process");
const fs = require("fs");
const path = require("path");
const { chromium } = require(process.env.PW_MODULE || "playwright");
const C = process.env.CONTAINER || "guacsel-e2e";
const URL = "https://127.0.0.1:" + (process.env.PORT || "19888");
const OUT = process.env.OUT || path.join(__dirname, "shots");
fs.mkdirSync(OUT, { recursive: true });
const PASS = "DemoPass-2024";
const sh = (cmd, user) => execFileSync("podman", ["exec"].concat(user ? ["-u", user] : [], [C, "bash", "-c", cmd]), { encoding: "utf8" });
let failed = 0;
function check(name, ok, detail) {
    console.log((ok ? "PASS " : "FAIL ") + name + (detail ? "  [" + detail + "]" : ""));
    if (!ok) failed++;
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function login(browser, user) {
    const ctx = await browser.newContext({ ignoreHTTPSErrors: true, viewport: { width: 1360, height: 900 } });
    const page = await ctx.newPage();
    const frames = [], reqs = [], logs = [];
    const cdp = await ctx.newCDPSession(page);
    await cdp.send("Network.enable");
    cdp.on("Network.webSocketFrameReceived", (e) => frames.push(e.response.payloadData));
    cdp.on("Network.webSocketFrameSent", (e) => frames.push(e.response.payloadData));
    page.on("request", (r) => reqs.push(r.url() + " " + JSON.stringify(r.headers())));
    page.on("console", (m) => logs.push(m.text()));
    page.on("pageerror", (e) => logs.push("PAGEERROR " + e.message));
    await page.goto(URL + "/");
    await page.fill("#login-user-input", user);
    await page.fill("#login-password-input", PASS);
    await page.click("#login-button");
    await page.waitForTimeout(3000);
    return { ctx, page, frames, reqs, logs, user };
}
const PLUGIN = URL + "/cockpit/@localhost/guac-rdp/index.html";
const decodeFrames = (frames) => frames.map((f) => {
    let d = ""; try { d = Buffer.from(f, "base64").toString("latin1"); } catch (e) { /* text frame */ }
    return f + "\n" + d;
}).join("\n");

(async () => {
    const browser = await chromium.launch({ args: ["--ignore-certificate-errors"] });
    const A = await login(browser, "alice");
    await A.page.goto(PLUGIN);
    await A.page.waitForSelector("#sessionbtn", { timeout: 20000 });

    // ---- 1. the Session modal offers Streaming only for the Isolated desktop ----
    await A.page.click("#sessionbtn");
    await A.page.waitForSelector("#sessioncard[open]");
    await A.page.waitForFunction(() => !document.getElementById("streamwrap").hidden, null, { timeout: 15000 });
    check("Streaming field visible (Selkies installed, broker reachable)", await A.page.isVisible("#streamwrap"));
    const opts = await A.page.$$eval("#streaming option", (o) => o.map((x) => x.value));
    check("options are guac / selkies", JSON.stringify(opts) === JSON.stringify(["guac", "selkies"]), opts.join(" | "));
    check("default is Guacamole", (await A.page.inputValue("#streaming")) === "guac");
    await A.page.selectOption("#target", "virtual");
    check("other scenarios: the selector stays enabled, Guacamole named, Selkies shown but disabled with the reason",
        !(await A.page.isDisabled("#streaming"))
        && (await A.page.$eval('#streaming option[value="selkies"]', (o) => o.disabled && /Isolated session only/.test(o.textContent)))
        && /Guacamole \(RDP\)/.test(await A.page.$eval('#streaming option[value="guac"]', (o) => o.textContent)));
    await A.page.selectOption("#target", "vnc");
    check("VNC targets name Guacamole (VNC)", /Guacamole \(VNC\)/.test(await A.page.$eval('#streaming option[value="guac"]', (o) => o.textContent)));
    await A.page.selectOption("#target", "isolated");
    check("Isolated: Streaming enabled, Selkies selectable",
        !(await A.page.isDisabled("#streaming")) && !(await A.page.$eval('#streaming option[value="selkies"]', (o) => o.disabled)));
    await A.page.screenshot({ path: path.join(OUT, "01-session-modal-streaming-choice.png") });
    await A.page.selectOption("#streaming", "selkies");
    await A.page.click("#sessionclose");

    // ---- 2. the choice persists per session (reload) ----
    await A.page.reload();
    await A.page.waitForSelector("#sessionbtn");
    await A.page.click("#sessionbtn");
    await A.page.waitForFunction(() => !document.getElementById("streamwrap").hidden, null, { timeout: 15000 });
    check("choice persists across a reload", (await A.page.inputValue("#streaming")) === "selkies");

    // ---- 3. connect: a real desktop ----
    const logMark = A.logs.length;                       // console output of THIS load only (b2 check below)
    await A.page.click("#go");
    await A.page.waitForSelector("#selkies-frame", { timeout: 90000 });
    const frame = A.page.frameLocator("#selkies-frame");
    await A.page.waitForFunction(() => (window.GuacSelkiesUI._state() || {}).phase === "ready", null, { timeout: 30000 });
    await frame.locator("video:visible, canvas:visible").first().waitFor({ timeout: 60000 });
    await sleep(4000);
    await A.page.screenshot({ path: path.join(OUT, "02-selkies-desktop-connected.png") });
    const cv = await A.page.frames().find((f) => f.url().includes("guac-rdp-selkies")).evaluate(() => {
        const c = [...document.querySelectorAll("video, canvas")].find((x) => x.offsetParent !== null);
        return c ? [c.videoWidth || c.width, c.videoHeight || c.height] : null; });
    check("Selkies client video surface is live in the iframe", !!cv && cv[0] > 100 && cv[1] > 100, JSON.stringify(cv));
    check("toolbar shows connected + key renewal info", /Connected\. Session key renews in/.test(await A.page.textContent("#selkies-state")), await A.page.textContent("#selkies-state"));
    // ---- 3a. b2: a normal load logs no CSP refusal except the documented api/status probe, and no AudioWorklet error ----
    const loadLogs = A.logs.slice(logMark);
    const csp = loadLogs.filter((l) => /Content Security Policy|violates the (following|document)|Refused to (connect|load|apply|execute)/i.test(l));
    const cspOther = csp.filter((l) => !/\/api\/status/.test(l));
    check("no CSP refusal on a normal Selkies load except the documented api/status probe (" + csp.length + " refusal lines, all api/status)",
        cspOther.length === 0, cspOther.slice(0, 4).join(" || "));
    const aw = loadLogs.filter((l) => /AudioWorklet/.test(l) && /error|unable|abort/i.test(l));
    check("no \"Error initializing Playback AudioWorklet\" (the data: worklet is loaded from a blob: URL)", aw.length === 0, aw.join(" || "));
    check("no uncaught page error while loading the Selkies frame", !loadLogs.some((l) => /^PAGEERROR/.test(l)), loadLogs.filter((l) => /^PAGEERROR/.test(l)).join(" || "));
    const listeners = sh("ss -H -tulnp | grep -v ':9090 ' || true").trim();
    check("no extra TCP/UDP listener (only Cockpit's 9090; Selkies is a unix socket)", listeners === "", listeners);
    check("Selkies socket is in the user's OWN runtime dir (0700, alice) and the socket is alice's",
        /drwx------ .* alice alice/.test(sh("ls -ld /run/user/1002")) && /^srw\S+ 1 alice/.test(sh("ls -l /run/user/1002/edy-rdp-selkies.sock")));
    // the desktop is a USER unit in alice's own systemd user manager, not a system unit with a private bus
    check("the desktop is edy-rdp-selkies.service in alice's user manager (not a system unit)",
        /^active/.test(sh("systemctl --user -M alice@.host is-active edy-rdp-selkies.service").trim()) &&
        sh("systemctl list-units 'edy-rdp-selkies@*' --no-legend | wc -l").trim() === "0");
    const kpid = sh("pgrep -o -u alice -x xterm || true").trim();
    const kenv = sh("tr '\\0' '\\n' < /proc/" + kpid + "/environ || true", "alice");   // as alice: root has no ptrace right inside the rootless container
    check("the desktop's processes run on the user's REAL runtime dir and session bus (no private bus)",
        kpid !== "" && /^XDG_RUNTIME_DIR=\/run\/user\/1002$/m.test(kenv) && /^DBUS_SESSION_BUS_ADDRESS=unix:path=\/run\/user\/1002\/bus$/m.test(kenv), kenv.split("\n").filter((l) => /XDG_RUNTIME|DBUS/.test(l)).join(" "));
    check("the desktop's cgroup is under user@1002.service", /user@1002\.service/.test(sh("cat /proc/" + kpid + "/cgroup || true")), sh("cat /proc/" + kpid + "/cgroup || true").trim());
    check("no NoNewPrivileges on the desktop (a login-equivalent session)", /^NoNewPrivs:\s+0/m.test(sh("cat /proc/" + kpid + "/status || true")));
    const pwStat = sh("stat -c '%U:%G' /run/edy-rdp-selkies-secret/1002.pw").trim();
    const acl = sh("getfacl -cp /run/edy-rdp-selkies-secret/1002.pw").trim().split("\n");
    check("upstream password file is root:root with an ACL for uid alice ONLY (no group read)",
        pwStat === "root:root" && acl.includes("user:alice:r--") && !acl.some((l) => /^group:[^:]/.test(l)) && /^group::---$/.test(acl.find((l) => l.startsWith("group::")) || ""), pwStat + " " + acl.join(" "));

    // ---- 3b. the frame is sandboxed and isolated from the page ----
    check("the iframe is sandbox=\"allow-scripts allow-pointer-lock\" with NO allow-same-origin", (await A.page.getAttribute("#selkies-frame", "sandbox")) === "allow-scripts allow-pointer-lock");
    const inner = A.page.frames().find((f) => f.url().includes("guac-rdp-selkies"));
    const iso = await inner.evaluate(() => {
        const t = (f) => { try { return String(f()); } catch (e) { return e.name; } };
        return { origin: window.origin, parentCockpit: t(() => window.parent.cockpit), topCockpit: t(() => window.top.cockpit),
                 parentDoc: t(() => window.parent.document), ownCockpit: typeof window.cockpit, ownGuac: typeof window.GuacSelkies,
                 topLoc: t(() => window.top.location.href), cookie: t(() => document.cookie), keysOnWindow: ["GuacSelkies", "GuacSelkiesLib", "GuacSelkiesUI", "cockpit", "brokerCall", "__SELKIES_KEY"].filter((k) => k in window) };
    });
    check("inside the frame: window.origin is opaque (null)", iso.origin === "null", iso.origin);
    check("inside the frame: parent.cockpit throws", iso.parentCockpit === "SecurityError", iso.parentCockpit);
    check("inside the frame: window.top.cockpit throws", iso.topCockpit === "SecurityError", iso.topCockpit);
    check("inside the frame: parent.document and top.location throw", iso.parentDoc === "SecurityError" && iso.topLoc === "SecurityError", iso.parentDoc + "/" + iso.topLoc);
    check("inside the frame: no cockpit, no GuacSelkies, nothing key/handle-shaped on window", iso.ownCockpit === "undefined" && iso.ownGuac === "undefined" && iso.keysOnWindow.length === 0, JSON.stringify(iso));
    const hdr = await A.page.evaluate(async () => (await fetch("/cockpit/@localhost/guac-rdp-selkies/index.html")).headers.get("content-security-policy"));
    check("served CSP of the Selkies package: no unsafe-eval, no unsafe-inline for scripts, no ws:/http: connect, script hash pinned",
        !/unsafe-eval/.test(hdr) && /script-src 'sha256-[A-Za-z0-9+\/=]+' blob:;/.test(hdr) && /connect-src blob: data:;/.test(hdr) && /default-src 'none'/.test(hdr), hdr);
    const mainCsp = await A.page.evaluate(async () => (await fetch("/cockpit/@localhost/guac-rdp/index.html")).headers.get("content-security-policy"));
    check("the guac-rdp page itself keeps Cockpit's default CSP (no eval, no blob scripts)", !/unsafe-eval/.test(mainCsp) && !/script-src[^;]*blob:/.test(mainCsp), mainCsp);
    const startsBefore = Number(sh("journalctl -u edy-rdp-selkies-broker --no-pager | grep -c 'event=start' || true").trim());
    const chan = await inner.evaluate(() => new Promise((res) => {
        const out = {};
        try { const w = new WebSocket("wss://" + new URL(location.href).host + "/cockpit/socket"); w.onopen = () => { out.opened = true; res(out); }; w.onerror = () => { out.error = true; setTimeout(() => res(out), 300); }; w.onclose = () => { out.closed = true; };
              setTimeout(() => res(out), 4000); } catch (e) { out.threw = e.name; res(out); }
    }));
    check("inside the frame: a WebSocket to Cockpit's socket cannot open (CSP + opaque origin)", !chan.opened, JSON.stringify(chan));
    const fetched = await inner.evaluate(async () => { try { const r = await fetch("/cockpit/login", { credentials: "include" }); return "got " + r.status; } catch (e) { return e.name; } });
    check("inside the frame: fetch() to the Cockpit origin is blocked", /TypeError/.test(fetched), fetched);
    await inner.evaluate(() => { try { window.parent.postMessage({ op: "start" }, "*"); window.parent.postMessage({ t: "start", selkiesReady: "x" }, "*"); } catch (e) { /* fine */ } });
    await sleep(1500);
    const startsAfter = Number(sh("journalctl -u edy-rdp-selkies-broker --no-pager | grep -c 'event=start' || true").trim());
    check("hostile postMessages from the frame to the page started nothing at the broker", startsAfter === startsBefore, startsBefore + " -> " + startsAfter);
    check("streaming still works inside the sandbox (stream is attached)", (await A.page.evaluate(() => window.GuacSelkiesUI._state())).streams >= 1);

    // ---- 4. typing reaches the remote desktop ----
    const marker = "typed-" + Date.now();
    const box = await A.page.locator("#selkies-frame").boundingBox();
    await A.page.mouse.click(box.x + 200, box.y + 150);
    await A.page.keyboard.type("touch ~/" + marker + "; echo OK" + marker, { delay: 25 });
    await A.page.keyboard.press("Enter");
    await sleep(2500);
    await A.page.screenshot({ path: path.join(OUT, "03-typed-into-remote.png") });
    check("keystrokes reached the remote session (file created by the typed command)",
        sh("test -f /home/alice/" + marker + " && echo yes || echo no").trim() === "yes");

    // ---- 4b. INSIDE the desktop: the user manager answers and a user scope can be created ----
    await A.page.keyboard.type("(systemctl --user is-system-running; systemd-run --user --scope true && echo scope-ok; echo bus=$DBUS_SESSION_BUS_ADDRESS) > ~/sd-" + marker + " 2>&1", { delay: 15 });
    await A.page.keyboard.press("Enter");
    await sleep(4000);
    const inside = sh("cat /home/alice/sd-" + marker + " 2>&1 || true");
    check("inside the desktop: `systemctl --user is-system-running` answers (running/degraded)", /^(running|degraded)$/m.test(inside), inside.trim());
    check("inside the desktop: `systemd-run --user --scope true` succeeds", /scope-ok/.test(inside), inside.trim());
    check("inside the desktop: the bus is the user's real one", /bus=unix:path=\/run\/user\/1002\/bus/.test(inside), inside.trim());

    // ---- 5. TTL renewal ----
    const ttl = sh("grep -E '^EDY_RDP_SELKIES_AUTH_TTL=' /opt/cockpit-guac-rdp/.env | tail -1").trim();
    const s0 = await A.page.evaluate(() => window.GuacSelkiesUI._state());
    await sleep(Number(process.env.RENEW_WAIT_MS || 45000));
    const s1 = await A.page.evaluate(() => window.GuacSelkiesUI._state());
    check("key renewed at half the TTL (" + ttl + "): renewals " + s0.renewals + " -> " + s1.renewals, s1.renewals >= s0.renewals + 1);
    const m2 = "after-ttl-" + Date.now();
    await A.page.mouse.click(box.x + 200, box.y + 150);
    await A.page.keyboard.type("touch ~/" + m2, { delay: 25 }); await A.page.keyboard.press("Enter");
    await sleep(2000);
    check("the stream is still alive and accepts input after more than one key lifetime",
        sh("test -f /home/alice/" + m2 + " && echo yes || echo no").trim() === "yes");
    await A.page.screenshot({ path: path.join(OUT, "04-after-ttl-renewals.png") });

    // ---- 6. a second user is denied ----
    const all = decodeFrames(A.frames);
    const keyM = [...all.matchAll(/"key":\s*"([A-Za-z0-9_-]{43})"/g)].map((m) => m[1]);
    const hM = all.match(/"session":\s*"([A-Za-z0-9_-]{43})"/);
    check("(setup) captured alice's key and session handle from the wire to attack with", keyM.length > 0 && !!hM, keyM.length + " keys");
    const pyAttempt = (user, req) => sh("python3 /tmp/bclient.py '" + JSON.stringify(req) + "'", user).trim();
    const lastKey = keyM[keyM.length - 1], handle = hM && hM[1];
    // the python client keeps the connection per call; attach needs a stream so treat any reply other than ok:true as denial
    const bobAttach = pyAttempt("bob", { op: "attach", key: lastKey, path: "/api/websockets" });
    check("bob + alice's stolen key: attach -> denied", /"error":\s*"denied"/.test(bobAttach), bobAttach);
    const bobIssue = pyAttempt("bob", { op: "issue", session: handle });
    check("bob + alice's session handle: issue -> denied", /"error":\s*"denied"/.test(bobIssue), bobIssue);
    const bobStop = pyAttempt("bob", { op: "stop", session: handle });
    check("bob + alice's session handle: stop -> denied", /"error":\s*"denied"/.test(bobStop), bobStop);
    const bobRenew = pyAttempt("bob", { op: "renew", key: lastKey });
    check("bob + alice's key: renew -> denied", /"error":\s*"denied"/.test(bobRenew), bobRenew);
    // alice herself, from a SECOND Cockpit login (a different bridge process): the key is pinned to the first
    const A2 = await login(browser, "alice");
    await A2.page.goto(PLUGIN); await A2.page.waitForSelector("#sessionbtn");
    const stolen = await A2.page.evaluate(async (k) => {
        const lib = window.GuacSelkiesLib; const enc = new TextEncoder(), dec = new TextDecoder();
        return await new Promise((res) => {
            const ch = cockpit.channel({ payload: "stream", unix: "/run/edy-rdp/selkies.sock", binary: true });
            ch.addEventListener("message", (e, d) => { res(dec.decode(d.subarray(5))); ch.close(); });
            ch.addEventListener("close", () => res("closed"));
            ch.send(lib.ctrlFrame({ op: "attach", key: k, path: "/api/websockets" }));
        });
    }, lastKey);
    check("alice's own key from a second Cockpit login (other bridge): attach -> denied", /"error":\s*"denied"/.test(stolen), stolen);
    // a user outside the cockpit-guac-rdp group cannot even reach the broker: no Streaming choice
    sh("id carol >/dev/null 2>&1 || (useradd -m -s /bin/bash carol && echo 'carol:" + PASS + "' | chpasswd)");
    const K = await login(browser, "carol");
    await K.page.goto(PLUGIN); await K.page.waitForSelector("#sessionbtn"); await sleep(2500);
    await K.page.click("#sessionbtn");
    check("a user outside the group does not see the Streaming choice", await K.page.isHidden("#streamwrap"));
    await K.ctx.close();
    // bob signs in through the UI: he gets his OWN desktop, never alice's
    const B = await login(browser, "bob");
    await B.page.goto(PLUGIN); await B.page.waitForSelector("#sessionbtn");
    await B.page.click("#sessionbtn");
    await B.page.waitForFunction(() => !document.getElementById("streamwrap").hidden, null, { timeout: 15000 });
    await B.page.selectOption("#streaming", "selkies"); await B.page.click("#go");
    await B.page.waitForSelector("#selkies-frame", { timeout: 90000 });
    await B.page.frameLocator("#selkies-frame").locator("video:visible, canvas:visible").first().waitFor({ timeout: 60000 });
    await sleep(3000);
    const bm = "bob-" + Date.now();
    const bbox = await B.page.locator("#selkies-frame").boundingBox();
    await B.page.mouse.click(bbox.x + 200, bbox.y + 150);
    await B.page.keyboard.type("touch ~/" + bm, { delay: 25 }); await B.page.keyboard.press("Enter");
    await sleep(2000);
    await B.page.screenshot({ path: path.join(OUT, "05-second-user-own-desktop.png") });
    check("bob's desktop is his own (marker in bob's home, not alice's)",
        sh("test -f /home/bob/" + bm + " && echo yes || echo no").trim() === "yes" && sh("test -f /home/alice/" + bm + " && echo yes || echo no").trim() === "no");
    check("two separate user units (one per user manager), two separate sockets",
        /^active/.test(sh("systemctl --user -M alice@.host is-active edy-rdp-selkies.service").trim()) &&
        /^active/.test(sh("systemctl --user -M bob@.host is-active edy-rdp-selkies.service").trim()) &&
        sh("ls /run/user/1002/edy-rdp-selkies.sock /run/user/1003/edy-rdp-selkies.sock | wc -l").trim() === "2");
    const audit = sh("journalctl -u edy-rdp-selkies-broker --no-pager | grep -c 'result=denied' || true").trim();
    check("denials were audited", Number(audit) >= 3, audit + " lines");

    // ---- 6b. uid policy: root, system uids and the relay account get no desktop ----
    sh("id daemon >/dev/null && usermod -aG cockpit-guac-rdp daemon");
    const polRoot = sh("python3 /tmp/bclient.py '{\"op\":\"start\"}'").trim();
    check("root: start -> denied", /"error":\s*"denied"/.test(polRoot), polRoot);
    const polSys = sh("runuser -u daemon -- python3 /tmp/bclient.py '{\"op\":\"start\"}'").trim();
    check("system uid (daemon): start -> denied", /"error":\s*"denied"/.test(polSys), polSys);
    const polRelay = sh("runuser -u edy-relay -- python3 /tmp/bclient.py '{\"op\":\"start\"}'").trim();
    check("the relay account (edy-relay): start -> denied", /"error":\s*"denied"/.test(polRelay), polRelay);
    check("none of them got a unit", sh("ls /run/user/0/edy-rdp-selkies.sock /run/user/1/edy-rdp-selkies.sock /run/edy-rdp-selkies-secret/0.pw 2>&1 | grep -c 'No such'").trim() === "3");

    // ---- 6c. b1: a second login of the SAME uid takes the desktop over cleanly; no ping-pong ----
    const brokerCount = (ev) => Number(sh("journalctl -u edy-rdp-selkies-broker --no-pager | grep -c 'event=" + ev + " uid=1002 result=ok' || true").trim());
    const sup0 = brokerCount("supersede"), att0 = brokerCount("attach");
    await A2.page.click("#sessionbtn");
    await A2.page.waitForFunction(() => !document.getElementById("streamwrap").hidden, null, { timeout: 15000 });
    await A2.page.selectOption("#streaming", "selkies"); await A2.page.click("#go");
    await A2.page.waitForSelector("#selkies-frame", { timeout: 90000 });
    await A2.page.frameLocator("#selkies-frame").locator("video:visible, canvas:visible").first().waitFor({ timeout: 60000 });
    await A.page.waitForSelector("#selkies-superseded", { timeout: 20000 });
    check("b1: the first page shows the notice \"opened in another window or tab\" with a Take it back button",
        /This Selkies desktop was opened in another window or tab/.test(await A.page.textContent("#selkies-superseded")) && await A.page.isVisible("#selkies-takeback"),
        await A.page.textContent("#selkies-superseded"));
    check("b1: the superseded page dropped its frame and its stream", (await A.page.$("#selkies-frame")) === null && (await A.page.evaluate(() => window.GuacSelkiesUI._state())).streams === 0);
    await A.page.screenshot({ path: path.join(OUT, "05b-superseded-notice.png") });
    const att1 = brokerCount("attach"), renew1 = (await A.page.evaluate(() => window.GuacSelkiesUI._state())).renewals;
    await sleep(Number(process.env.PINGPONG_WAIT_MS || 35000));        // > the 3 s grace + backoffs + one key renewal (TTL 30 s)
    const st1 = await A.page.evaluate(() => window.GuacSelkiesUI._state());
    check("b1: no ping-pong: the superseded page did NOT re-attach on its own (attach lines " + att0 + " -> " + att1 + " -> " + brokerCount("attach") + ")",
        brokerCount("attach") === att1 && att1 === att0 + 1 && (await A.page.$("#selkies-frame")) === null);
    check("b1: exactly one supersede audit line, with no key or handle", brokerCount("supersede") === sup0 + 1 &&
        !sh("journalctl -u edy-rdp-selkies-broker --no-pager | grep 'event=supersede' || true").match(/key=|session=|[A-Za-z0-9_-]{43}/));
    check("b1: key renewal kept running while superseded and is not a re-attach (renewals " + renew1 + " -> " + st1.renewals + ")", st1.renewals + st1.reissues > renew1 && st1.superseded === true);
    check("b1: the newest page still owns a live stream", (await A2.page.evaluate(() => window.GuacSelkiesUI._state())).streams >= 1 && (await A2.page.$("#selkies-superseded")) === null);
    await A.page.click("#selkies-takeback");
    await A.page.waitForSelector("#selkies-frame", { timeout: 60000 });
    await A.page.frameLocator("#selkies-frame").locator("video:visible, canvas:visible").first().waitFor({ timeout: 60000 });
    await A2.page.waitForSelector("#selkies-superseded", { timeout: 20000 });
    check("b1: Take it back re-attaches on the click and supersedes the other page the same way", brokerCount("supersede") === sup0 + 2 && (await A.page.$("#selkies-superseded")) === null);
    const att2 = brokerCount("attach"); await sleep(15000);
    check("b1: no ping-pong after the take-back either", brokerCount("attach") === att2 && (await A2.page.$("#selkies-frame")) === null);
    await A2.ctx.close();

    // ---- 7. leak scan: storage, cookies, frames, URLs, console ----
    const upstream = sh("cat /run/edy-rdp-selkies-secret/1002.pw").trim();
    const basic = Buffer.from("edy:" + upstream).toString("base64");
    const store = await A.page.evaluate(() => JSON.stringify({ ls: Object.entries(localStorage), ss: Object.entries(sessionStorage), ck: document.cookie }));
    const innerStore = await A.page.frames().find((f) => f.url().includes("guac-rdp-selkies")).evaluate(
        () => JSON.stringify({ ls: Object.entries(localStorage), ss: Object.entries(sessionStorage), ck: document.cookie }));
    const jar = JSON.stringify(await A.ctx.cookies());
    const allSecrets = keyM.concat(handle ? [handle] : []);
    const leaks = [];
    for (const [where, text] of [["localStorage/sessionStorage/document.cookie", store + innerStore], ["cookie jar", jar],
            ["request URLs+headers", A.reqs.join("\n")], ["console", A.logs.join("\n")], ["page url", A.page.url()]]) {
        for (const s of allSecrets) if (text.includes(s)) leaks.push("key/handle in " + where);
        if (text.includes(upstream) || text.includes(basic)) leaks.push("upstream password in " + where);
    }
    const wire = decodeFrames(A.frames);
    if (wire.includes(upstream) || wire.includes(basic)) leaks.push("upstream password in WebSocket frames");
    check("leak scan: no key/handle in storage, cookies, URLs, headers or console; no upstream password anywhere (" + A.frames.length + " frames scanned)", leaks.length === 0, leaks.join("; "));
    const names = JSON.parse(jar).map((c) => c.name + "(httpOnly=" + c.httpOnly + ")");
    check("only Cockpit's own HttpOnly cookie exists", names.length === 1 && /^cockpit/.test(names[0]) && /httpOnly=true/.test(names[0]), names.join(","));
    const gs = await A.page.evaluate(() => ({ g: typeof window.GuacSelkies, lib: Object.keys(window.GuacSelkiesLib || {}) }));
    check("no window.GuacSelkies facade exists for the frame to reach", gs.g === "undefined", JSON.stringify(gs));

    // ---- 8. dependency tab ----
    await A.page.click("#tab-deps");
    await A.page.waitForFunction(() => /installed 2\./.test(document.getElementById("deps-selkies-body").textContent), null, { timeout: 20000 });
    await A.page.screenshot({ path: path.join(OUT, "06-dependencies-tab-selkies-row.png") });
    check("Dependencies tab lists Selkies (installed, pinned, client version)", /Pinned release[\s\S]*2\.3\.0/.test(await A.page.textContent("#deps-selkies-body")));
    await A.page.click("#tab-connect");

    // ---- 9. disconnect keeps the desktop; end session stops it and revokes ----
    await A.page.click("#selkies-disconnect");
    await sleep(1500);
    check("Disconnect removes the frame and leaves the desktop running", (await A.page.$("#selkies-frame")) === null && /^active/.test(sh("systemctl --user -M alice@.host is-active edy-rdp-selkies.service").trim()));
    await A.page.click("#sessionbtn"); await A.page.click("#go");
    check("the Session modal closes itself when Selkies connects", await A.page.isHidden("#sessioncard"));
    await A.page.waitForSelector("#selkies-frame", { timeout: 60000 });
    await A.page.frameLocator("#selkies-frame").locator("video:visible, canvas:visible").first().waitFor({ timeout: 60000 });
    check("reconnect lands on the same running desktop (marker file still there)", sh("test -f /home/alice/" + marker + " && echo yes || echo no").trim() === "yes");
    await A.page.click("#selkies-end");
    await sleep(4000);
    check("End session stops the unit and removes the socket and password file",
        /inactive|failed/.test(sh("systemctl --user -M alice@.host is-active edy-rdp-selkies.service || true")) &&
        sh("ls /run/user/1002/edy-rdp-selkies.sock /run/edy-rdp-selkies-secret/1002.pw /run/edy-rdp-selkies-secret/1002.env 2>&1 | grep -c 'No such' || true").trim() === "3");
    check("no process of the desktop survives End session (xterm gone, incl. anything outside the unit cgroup)",
        sh("pgrep -u alice -x xterm | wc -l").trim() === "0");
    await A.page.screenshot({ path: path.join(OUT, "07-after-end-session.png") });

    // ---- 10. "Log off remote desktop" (the broker stops the desktop from outside the page): Connect comes back ----
    await A.page.click("#sessionbtn"); await A.page.click("#go");
    await A.page.waitForSelector("#selkies-frame", { timeout: 60000 });
    check("while connected: Connect disabled, Disconnect enabled", (await A.page.isDisabled("#go")) && !(await A.page.isDisabled("#stop")));
    sh("runuser -u alice -- /usr/libexec/edy-rdp/edy-rdp-selkies-logoff; true");
    await A.page.waitForFunction(() => !document.getElementById("go").disabled, null, { timeout: 60000 });
    check("after a broker-side stop: Connect enabled, never both buttons disabled",
        !(await A.page.isDisabled("#go")) && (await A.page.isDisabled("#stop")));
    check("the page says the desktop was logged off, and no frame or reconnect is left",
        /logged off/.test(await A.page.textContent("#status")) && (await A.page.$("#selkies-frame")) === null);
    check("the logoff stopped the unit", /inactive|failed/.test(sh("systemctl --user -M alice@.host is-active edy-rdp-selkies.service || true")));

    await browser.close();
    console.log(failed ? "\nE2E FAILED: " + failed + " check(s)" : "\nE2E OK");
    process.exit(failed ? 1 : 0);
})().catch((e) => { console.log("E2E ERROR", e); process.exit(2); });
