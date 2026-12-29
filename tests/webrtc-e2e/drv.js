const { chromium } = require('/home/eddie/.npm/_npx/db89d7302a373f10/node_modules/playwright-core');
const sc = process.argv[2] || 'rtc'; const T0 = Date.now(); const out = { scenario: sc }; const L = (...a) => console.log('t+' + ((Date.now() - T0) / 1000).toFixed(1), ...a);
(async () => {
  const b = await chromium.launch({ headless: true, args: ['--autoplay-policy=no-user-gesture-required', '--no-sandbox', ...(process.env.NORESOLVE ? [] : ['--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 192.168.71.14']), '--ignore-certificate-errors', '--disable-features=WebRtcHideLocalIpsWithMdns'] });
  const ctx = await b.newContext({ viewport: { width: 1280, height: 720 } });
  await ctx.addInitScript(() => {
    const O = window.RTCPeerConnection; if (!O) return; window.__rtcCfgs = []; window.__pcs = [];
    window.RTCPeerConnection = function (c, k) { window.__rtcCfgs.push(JSON.stringify(c || null)); const p = new O(c, k); window.__pcs.push(p); return p; };
    window.RTCPeerConnection.prototype = O.prototype;
  });
  const page = await ctx.newPage();
  const q = sc.startsWith('rtc') ? 'tr=webrtc' : 'tr=websocket';
  await page.goto('https://192.168.71.14:8081/page.html?' + q + (sc.includes('lan') ? '&cn=lan' : '') + '&popout=1');
  await page.evaluate(() => window.__ready);
  const want = sc.startsWith('rtc') ? 'webrtc' : 'websocket';
  await page.evaluate((w) => { const s = document.getElementById('opt-transport'); s.value = w; s.dispatchEvent(new Event('change')); window.GuacSelkiesUI.connect(); }, want);
  const fr = () => page.frames().find((f) => /guac-rdp-selkies/.test(f.url()));
  const stat = async () => { const f = fr(); if (!f) return null; try { return await f.evaluate(async () => { const pc = (window.__pcs || [])[0]; if (!pc) return { pcs: 0 }; const o = { conn: pc.connectionState, cands: [], codecs: [] };
      (await pc.getStats()).forEach((v) => { if (v.type === 'inbound-rtp' && v.kind === 'video') { o.fd = v.framesDecoded; o.w = v.frameWidth; o.h = v.frameHeight; }
        if (v.type === 'inbound-rtp' && v.kind === 'audio') { o.abytes = v.bytesReceived; o.apkts = v.packetsReceived; o.alevel = v.audioLevel; o.aenergy = v.totalAudioEnergy; }
        if (v.type === 'codec') o.codecs.push(v.mimeType); if (v.type === 'remote-candidate') o.cands.push(v.ip + ':' + v.port + '/' + v.candidateType); }); return o; }); } catch (e) { return { err: String(e).slice(0, 80) }; } };
  let last = null;
  for (let i = 0; i < 40; i++) { await page.waitForTimeout(1000); last = await stat(); if (last && (last.fd > 20 || (sc === 'ws' && i > 8))) break; }
  await page.waitForTimeout(6000); last = await stat(); L('stat', JSON.stringify(last)); out.final = last;
  out.pair = await fr()?.evaluate(async () => { const pc = (window.__pcs || [])[0]; if (!pc) return null; const s = await pc.getStats(); let t = null; s.forEach((v) => { if (v.type === 'transport' && v.selectedCandidatePairId) t = s.get(v.selectedCandidatePairId); }); if (!t) return null; const l = s.get(t.localCandidateId), r = s.get(t.remoteCandidateId); return { state: t.state, local: l.candidateType + ' ' + l.protocol + ' ' + (l.address || l.ip) + ':' + l.port, remote: r.candidateType + ' ' + r.protocol + ' ' + (r.address || r.ip) + ':' + r.port, rx: t.bytesReceived, tx: t.bytesSent }; }).catch((e) => String(e));
  out.rtcCfgs = await (async () => { const f = fr(); return f ? await f.evaluate(() => window.__rtcCfgs || []).catch(() => []) : []; })();
  out.status = await page.evaluate(() => window.__E.status.slice(-2)); out.toasts = await page.evaluate(() => window.__E.toasts.map((t) => t[0]));
  console.log('RESULT ' + JSON.stringify(out)); await b.close();
})().catch((e) => { console.log('ERR', String(e).slice(0, 400)); process.exit(1); });
