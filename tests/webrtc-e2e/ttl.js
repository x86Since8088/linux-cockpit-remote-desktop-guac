const { chromium } = require('/home/eddie/.npm/_npx/db89d7302a373f10/node_modules/playwright-core');
const R = { samples: [] }; const T0 = Date.now();
(async () => {
  const b = await chromium.launch({ headless: true, args: ['--autoplay-policy=no-user-gesture-required', '--no-sandbox', '--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 192.168.71.14', '--ignore-certificate-errors'] });
  const ctx = await b.newContext({ viewport: { width: 1280, height: 720 } });
  await ctx.addInitScript(() => { const O = window.RTCPeerConnection; if (!O) return; window.__pcs = []; window.RTCPeerConnection = function (c, k) { const p = new O(c, k); window.__pcs.push(p); return p; }; window.RTCPeerConnection.prototype = O.prototype; });
  const page = await ctx.newPage(); await page.goto('https://192.168.71.14:8081/page.html?popout=1&tr=webrtc'); await page.evaluate(() => window.__ready);
  await page.evaluate(() => { const s = document.getElementById('opt-transport'); s.value = 'webrtc'; s.dispatchEvent(new Event('change')); window.GuacSelkiesUI.connect(); });
  const fr = () => page.frames().find((f) => /guac-rdp-selkies/.test(f.url()));
  const stat = async () => { const f = fr(); if (!f) return null; return f.evaluate(async () => { const pc = (window.__pcs || [])[0]; if (!pc) return null; const o = { c: pc.connectionState }; (await pc.getStats()).forEach((v) => { if (v.type === 'inbound-rtp' && v.kind === 'video') o.f = v.framesDecoded; }); return o; }).catch(() => null); };
  const dur = +process.argv[3] || 110;
  while ((Date.now() - T0) / 1000 < dur) { await page.waitForTimeout(5000); const s = await stat(); R.samples.push([Math.round((Date.now() - T0) / 1000), s && s.c, s && s.f]); }
  R.toasts = await page.evaluate(() => window.__E.toasts.map((t) => t[0]));
  console.log('TTL ' + JSON.stringify(R)); await b.close();
})().catch((e) => { console.log('ERR', String(e).slice(0, 300), JSON.stringify(R)); process.exit(1); });
