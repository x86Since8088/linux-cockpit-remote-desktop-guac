// SPDX-License-Identifier: BSD-3-Clause
// A tiny DOM for the application bar and hamburger tests: elements with attributes, children, classList, listeners and dispatch().
'use strict';
class El {
  constructor(tag, doc) {
    this.tagName = String(tag).toUpperCase(); this.ownerDocument = doc; this.children = []; this.parentNode = null; this.attrs = {}; this.style = {};
    this.listeners = {}; this._text = ''; this.hidden = false; this.disabled = false; this.value = ''; this.offsetWidth = 40; this.offsetHeight = 40;
    const set = new Set(); this._classes = set;
    this.classList = { add: (...c) => c.forEach((x) => set.add(x)), remove: (...c) => c.forEach((x) => set.delete(x)), contains: (c) => set.has(c),
                       toggle: (c, on) => { const v = on === undefined ? !set.has(c) : !!on; v ? set.add(c) : set.delete(c); return v; } };
  }
  set className(v) { this._classes.clear(); String(v).split(/\s+/).filter(Boolean).forEach((c) => this._classes.add(c)); }
  get className() { return [...this._classes].join(' '); }
  set id(v) { this.attrs.id = String(v); } get id() { return this.attrs.id || ''; }
  set title(v) { this.attrs.title = String(v); } get title() { return this.attrs.title || ''; }
  set textContent(v) { this.children.forEach((c) => { c.parentNode = null; }); this.children = []; this._text = String(v); }
  get textContent() { return this._text + this.children.map((c) => c.textContent).join(''); }
  setAttribute(k, v) { this.attrs[k] = String(v); if (k === 'hidden') this.hidden = true; if (k === 'class') this.className = v; if (k === 'disabled') this.disabled = true; }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  removeAttribute(k) { delete this.attrs[k]; if (k === 'hidden') this.hidden = false; }
  appendChild(c) { if (c.parentNode) c.parentNode.removeChild(c); c.parentNode = this; this.children.push(c); return c; }
  removeChild(c) { this.children = this.children.filter((x) => x !== c); c.parentNode = null; return c; }
  addEventListener(t, fn, cap) { (this.listeners[t] = this.listeners[t] || []).push({ fn, cap: !!cap }); }
  removeEventListener(t, fn) { this.listeners[t] = (this.listeners[t] || []).filter((x) => x.fn !== fn); }
  contains(n) { for (let x = n; x; x = x.parentNode) if (x === this) return true; return false; }
  setPointerCapture() {} releasePointerCapture() {} focus() { this.ownerDocument.activeElement = this; this.ownerDocument.focusLog.push(this); }
  querySelector(sel) { const find = (n) => { for (const c of n.children) { if (sel.split(',').some((s) => s.startsWith('button') ? c.tagName === 'BUTTON' && !c.disabled : c.tagName === s.toUpperCase())) return c; const r = find(c); if (r) return r; } return null; }; return find(this); }
  all(tag) { const out = []; const w = (n) => n.children.forEach((c) => { if (!tag || c.tagName === tag.toUpperCase()) out.push(c); w(c); }); w(this); return out; }
  byId(id) { return this.all().find((c) => c.id === id) || null; }
  click() { this.dispatch('click', { detail: 1, target: this }); }
  // dispatch an event to the listeners of this element (capture listeners first), then bubble to the parents unless stopped
  dispatch(type, ev) {
    ev = Object.assign({ type, target: this, stopped: false, prevented: false, stopPropagation() { this.stopped = true; }, preventDefault() { this.prevented = true; } }, ev || {});
    ev.target = ev.target || this;
    for (let n = this; n && !ev.stopped; n = n.parentNode) (n.listeners[type] || []).forEach((l) => l.fn(ev));
    return ev;
  }
}
class Doc {
  constructor() {
    this.focusLog = []; this.activeElement = null; this.listeners = {};
    this.body = new El('body', this); this.documentElement = new El('html', this); this.fullscreenElement = null;
  }
  createElement(t) { return new El(t, this); }
  getElementById(id) { return this.body.byId(id); }
  addEventListener(t, fn, cap) { (this.listeners[t] = this.listeners[t] || []).push({ fn, cap: !!cap }); }
  // an event on the document (capture listeners run on it directly)
  fire(type, ev) { ev = Object.assign({ type, stopPropagation() {}, preventDefault() { this.prevented = true; } }, ev || {}); (this.listeners[type] || []).forEach((l) => l.fn(ev)); return ev; }
}
function fakeWin(doc, w, h) {
  const store = {}, l = {};
  return { innerWidth: w || 800, innerHeight: h || 600, document: doc, listeners: l, addEventListener(t, fn) { (l[t] = l[t] || []).push(fn); },
           fire(t, ev) { (l[t] || []).forEach((f) => f(ev || {})); },
           storage: { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = String(v); }, _s: store } };
}
module.exports = { El, Doc, fakeWin };
