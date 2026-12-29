const { chromium } = require('/home/eddie/.npm/_npx/db89d7302a373f10/node_modules/playwright-core');
const R = {}; const T0 = Date.now(); const L = (...a) => console.log('t+' + ((Date.now() - T0) / 1000).toFixed(1), ...a);
(async () => {
  const b = await chromium.launch({ headless: true, args: ['--autoplay-policy=no-user-gesture-required', '--no-sandbox', '--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 192.168.71.14', '--ignore-certificate-errors'] });
  const ctx = await b.newContext({ viewport: { width: 1280, height: 720 } });
  await ctx.addInitScript(() => { const O = window.RTCPeerConnection; if (!O) return; window.__pcs = []; window.RTCPeerConnection = function (c, k) { const p = new O(c, k); window.__pcs.push(p); p.addEventListener('track', (e) => { (window.__tracks = window.__tracks || []).push(e.track.kind + ':' + e.streams.length); }); return p; }; window.RTCPeerConnection.prototype = O.prototype; });
  const page = await ctx.newPage();
  await page.goto('https://192.168.71.14:8081/page.html?tr=webrtc&popout=1'); await page.evaluate(() => window.__ready);
  await page.evaluate(() => { const s = document.getElementById('opt-transport'); s.value = 'webrtc'; s.dispatchEvent(new Event('change')); window.GuacSelkiesUI.connect(); });
  const fr = () => page.frames().find((f) => /guac-rdp-selkies/.test(f.url()));
  const astat = async () => fr().evaluate(async () => { const pc = window.__pcs[0]; const o = { els: Array.from(document.querySelectorAll('audio,video')).map((e) => e.tagName + ':' + e.muted + ':' + (e.srcObject ? e.srcObject.getAudioTracks().length + 'a' + e.srcObject.getVideoTracks().length + 'v' : 'nosrc') + ':paused=' + e.paused), tracks: window.__tracks || [] };
    (await pc.getStats()).forEach((v) => { if (v.type === 'inbound-rtp' && v.kind === 'audio') { o.bytes = v.bytesReceived; o.pk = v.packetsReceived; o.level = v.audioLevel; o.energy = v.totalAudioEnergy; o.concealed = v.concealedSamples; o.samples = v.totalSamplesReceived; } }); return o; });
  for (let i = 0; i < 30; i++) { await page.waitForTimeout(1000); const f = fr(); if (f && await f.evaluate(() => (window.__pcs[0] || {}).connectionState).catch(() => '') === 'connected') break; }
  await page.waitForTimeout(+process.env.AUD_WAIT || 3000);
  const a1 = await astat(); await page.waitForTimeout(3000); const a2 = await astat();
  R.a1 = a1; R.a2 = a2; R.bytesDelta = (a2.bytes || 0) - (a1.bytes || 0); R.energyDelta = (a2.energy || 0) - (a1.energy || 0);
  const nonce = fr().url().split('#')[1];
  const mute = async (on) => { await page.evaluate(([n, on]) => document.querySelector('iframe').contentWindow.postMessage({ selkiesCapture: n, cmd: 'mute', on }, '*'), [nonce, on]); await page.waitForTimeout(800); return fr().evaluate(() => Array.from(document.querySelectorAll('audio,video')).map((e) => e.tagName + ':' + e.muted)); };
  R.muted = await mute(true); R.unmuted = await mute(false);
  console.log('AUD ' + JSON.stringify(R)); await b.close();
})().catch((e) => { console.log('ERR', String(e).slice(0, 400), JSON.stringify(R)); process.exit(1); });
