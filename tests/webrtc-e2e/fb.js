const { chromium } = require('/home/eddie/.npm/_npx/db89d7302a373f10/node_modules/playwright-core');
const R = {}; const T0 = Date.now(); const L = (...a) => console.log('t+' + ((Date.now() - T0) / 1000).toFixed(1), ...a);
(async () => {
  const b = await chromium.launch({ headless: true, args: ['--no-sandbox', '--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 192.168.71.14', '--ignore-certificate-errors'] });
  const page = await (await b.newContext({ viewport: { width: 1280, height: 720 } })).newPage();
  await page.goto('https://192.168.71.14:8081/page.html?popout=1'); await page.evaluate(() => window.__ready);
  await page.evaluate(() => { const s = document.getElementById('opt-transport'); s.value = 'webrtc'; s.dispatchEvent(new Event('change')); window.GuacSelkiesUI.connect(); });
  for (let i = 0; i < 25; i++) { await page.waitForTimeout(1000); if (await page.evaluate(() => window.__E.toasts.length)) { R.toastAfter = i + 1; break; } }
  R.toast = await page.evaluate(() => window.__E.toasts[0]); R.state1 = await page.evaluate(() => window.GuacSelkiesUI._state().transport);
  await page.click('#idle-toasts button'); const tc = Date.now(); L('clicked');
  for (let i = 0; i < 30; i++) { await page.waitForTimeout(1000); R.state2 = await page.evaluate(() => window.GuacSelkiesUI._state().transport); if (R.state2 === 'websocket') break; }
  R.stateSwitchSecs = (Date.now() - tc) / 1000; let px = 0; while (Date.now() - tc < 30000) { const g = page.frames().find((x) => /guac-rdp-selkies/.test(x.url())); px = g ? await g.evaluate(() => { const c = document.querySelector('canvas'); if (!c || !c.width) return 0; const t = document.createElement('canvas'); t.width = 64; t.height = 36; const x = t.getContext('2d'); x.drawImage(c, 0, 0, 64, 36); return x.getImageData(0, 0, 64, 36).data.filter((v, i) => i % 4 !== 3 && v > 40).length; }).catch(() => 0) : 0; if (px > 50) break; await page.waitForTimeout(250); }
  R.pictureAfterClickSecs = px > 50 ? (Date.now() - tc) / 1000 : null; R.litPixels = px;
  await page.waitForTimeout(8000);
  R.bar = await page.evaluate(() => document.getElementById('selkies-state').textContent);
  const f = page.frames().find((x) => /guac-rdp-selkies/.test(x.url()));
  R.frame = f ? await f.evaluate(() => ({ canvas: document.querySelectorAll('canvas').length, text: document.body.innerText.slice(0, 40) })).catch((e) => String(e)) : null;
  console.log('FB ' + JSON.stringify(R)); await b.close();
})().catch((e) => { console.log('ERR', String(e).slice(0, 300), JSON.stringify(R)); process.exit(1); });
