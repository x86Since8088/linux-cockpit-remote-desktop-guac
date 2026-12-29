const { chromium } = require('/home/eddie/.npm/_npx/db89d7302a373f10/node_modules/playwright-core');
const TR = process.argv[2] === 'ws' ? 'websocket' : 'webrtc'; const R = {}; const T0 = Date.now(); const L = (...a) => console.log('t+' + ((Date.now() - T0) / 1000).toFixed(1), ...a);
(async () => {
  const b = await chromium.launch({ headless: true, args: ['--autoplay-policy=no-user-gesture-required', '--no-sandbox', '--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 192.168.71.14', '--ignore-certificate-errors'] });
  const ctx = await b.newContext({ viewport: { width: 1280, height: 720 } }); await ctx.grantPermissions(['clipboard-read', 'clipboard-write'], { origin: 'https://192.168.71.14:8081' });
  await ctx.addInitScript(() => { const O = window.RTCPeerConnection; if (!O) return; window.__pcs = []; window.RTCPeerConnection = function (c, k) { const p = new O(c, k); window.__pcs.push(p); return p; }; window.RTCPeerConnection.prototype = O.prototype; });
  const page = await ctx.newPage(); const logs = []; page.on('console', (m) => logs.push(m.text().slice(0, 100)));
  await page.goto('https://192.168.71.14:8081/page.html?popout=1&tr=' + TR); await page.evaluate(() => window.__ready);
  await page.evaluate((tr) => { const s = document.getElementById('opt-transport'); s.value = tr; s.dispatchEvent(new Event('change')); window.GuacSelkiesUI.connect(); }, TR);
  const fr = () => page.frames().find((f) => /guac-rdp-selkies/.test(f.url()));
  for (let i = 0; i < 30; i++) { await page.waitForTimeout(1000); if (TR === 'webrtc') { const c = await fr()?.evaluate(() => (window.__pcs[0] || {}).connectionState).catch(() => ''); if (c === 'connected') break; } else if (i > 6) break; }
  await page.bringToFront(); const read = () => page.evaluate(() => navigator.clipboard.readText().catch((e) => 'ERR ' + e.message));
  const poll = async (re, secs) => { for (let i = 0; i < secs; i++) { const t = await read(); if (re.test(t)) return t; await page.waitForTimeout(1000); } return await read(); };
  await page.evaluate(() => navigator.clipboard.writeText('SEED-0')); L('connected');
  const t1 = await poll(/FROM-DESKTOP/, 14); R.small = t1 === 'FROM-DESKTOP-ÄÖü-91c2'; L('small', JSON.stringify(t1).slice(0, 40));
  await page.evaluate(() => navigator.clipboard.writeText('FROM-BROWSER-ä-7f3a')); await page.mouse.click(400, 300); await page.keyboard.press('Control+v'); await page.waitForTimeout(2500); L('pasted');
  const t2 = await poll(/^ÄÖü-big/, 25); R.bigLen = t2.length; R.big = t2.length === 2500 * 100 || t2.length > 200000; L('big', t2.length);
  await page.evaluate(() => { const c = document.getElementById('opt-clipboard'); c.checked = false; c.dispatchEvent(new Event('change')); }); await page.waitForTimeout(800);
  await page.evaluate(() => navigator.clipboard.writeText('SEED-OFF')); await page.waitForTimeout(20000);
  const t3 = await read(); R.offHeld = t3 === 'SEED-OFF'; L('off', JSON.stringify(t3).slice(0, 30));
  R.leaks = logs.filter((l) => /FROM-DESKTOP|FROM-BROWSER|big-/.test(l)).length;
  console.log('CLIP ' + JSON.stringify(R)); await b.close();
})().catch((e) => { console.log('ERR', String(e).slice(0, 300), JSON.stringify(R)); process.exit(1); });
