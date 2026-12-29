const { chromium } = require('/home/eddie/.npm/_npx/db89d7302a373f10/node_modules/playwright-core'); const fs = require('fs');
const R = {}; const T0 = Date.now(); const L = (...a) => console.log('t+' + ((Date.now() - T0) / 1000).toFixed(1), ...a);
(async () => {
  const b = await chromium.launch({ headless: true, args: ['--autoplay-policy=no-user-gesture-required', '--no-sandbox', '--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 192.168.71.14', '--ignore-certificate-errors'] });
  const ctx = await b.newContext({ viewport: { width: 1280, height: 720 } });
  await ctx.addInitScript(() => { const O = window.RTCPeerConnection; if (!O) return; window.__pcs = []; window.RTCPeerConnection = function (c, k) { const p = new O(c, k); window.__pcs.push(p); return p; }; window.RTCPeerConnection.prototype = O.prototype; });
  const page = await ctx.newPage(); await page.goto('https://192.168.71.14:8081/page.html?popout=1&tr=webrtc'); await page.evaluate(() => window.__ready);
  await page.evaluate(() => { const s = document.getElementById('opt-transport'); s.value = 'webrtc'; s.dispatchEvent(new Event('change')); window.GuacSelkiesUI.connect(); });
  const fr = () => page.frames().find((f) => /guac-rdp-selkies/.test(f.url()));
  const stat = async () => { const f = fr(); if (!f) return null; return f.evaluate(async () => { const pc = (window.__pcs || [])[0]; if (!pc) return null; const o = { conn: pc.connectionState }; (await pc.getStats()).forEach((v) => { if (v.type === 'inbound-rtp' && v.kind === 'video') { o.fd = v.framesDecoded; o.w = v.frameWidth; o.h = v.frameHeight; } }); return o; }).catch(() => null); };
  for (let i = 0; i < 30; i++) { await page.waitForTimeout(1000); const s = await stat(); if (s && s.conn === 'connected' && s.fd > 10) break; }
  const a = await stat(); await page.waitForTimeout(4000); const c2 = await stat(); R.fps = +((c2.fd - a.fd) / 4).toFixed(1); L('fps', R.fps);
  const geo = Object.fromEntries(fs.readFileSync('/run/gwl-test/xevgeo', 'utf8').split('\n').filter((l) => l.includes('=')).map((l) => l.split('=')));
  const sc = 1280 / c2.w; const px = (+geo.X + (+geo.WIDTH) / 2) * sc, py = (+geo.Y + (+geo.HEIGHT) / 2) * sc;
  await page.mouse.move(px - 40, py - 20); await page.mouse.move(px, py, { steps: 6 }); await page.mouse.click(px, py); await page.waitForTimeout(300);
  for (const k of ['a', 'b', 'Enter']) await page.keyboard.press(k); await page.waitForTimeout(600);
  await page.setViewportSize({ width: 1000, height: 600 }); await page.waitForTimeout(3500); R.afterResize = await stat();
  await page.mouse.click(px, py); await page.evaluate(() => window.GuacSelkiesUI.capture && window.GuacSelkiesUI.capture()); await page.waitForTimeout(800);
  R.locked = await fr().evaluate(() => !!document.pointerLockElement).catch(() => null);
  const h0 = await stat(); await fr().evaluate(() => { Object.defineProperty(document, 'hidden', { value: true, configurable: true }); document.dispatchEvent(new Event('visibilitychange')); }); await page.waitForTimeout(6000); const h1 = await stat(); R.hiddenFrames = h1.fd - h0.fd;
  console.log('FEAT ' + JSON.stringify(R)); await b.close();
})().catch((e) => { console.log('ERR', String(e).slice(0, 300), JSON.stringify(R)); process.exit(1); });
