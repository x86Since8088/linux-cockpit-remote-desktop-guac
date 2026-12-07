// SPDX-License-Identifier: BSD-3-Clause
//
// hamburger.js -- the floating, movable menu button of every pop-out window (desktop, virtual monitor and application).
// The pop-out's control bar (#seatbar) is no longer a reserved strip: the stream gets the whole window, and a small semi-transparent
// round button floats over it. A click opens the bar's contents as a panel anchored to the button; Esc, a click outside, or a click into
// the stream closes it. The button can be dragged (pointer events: mouse, pen and touch), is clamped to the viewport, remembers its
// place per window kind ("desktop" / "app") in localStorage and is re-clamped when the window is resized. A drag is never a click, and
// nothing done on the button or the panel reaches the remote session. While the panel is closed nothing here takes keyboard focus from
// the stream (a mouse press on the button does not focus it; opening by keyboard moves focus into the panel, closing gives it back).
(function (global) {
    "use strict";

    var KEY = "edy-rdp-hamburger-";
    var MARGIN = 8, GAP = 6, DRAG_PX = 4;
    var KINDS = { desktop: 1, app: 1 };

    function num(v) { return typeof v === "number" && isFinite(v); }
    function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }

    // opts: {win, doc, storage, kind, panel (the #seatbar element), returnFocus(), onToggle(open)}
    function create(opts) {
        var win = opts.win || global, doc = opts.doc || global.document, store = opts.storage || null;
        var kind = KINDS[opts.kind] ? opts.kind : "desktop", panel = opts.panel, size = opts.size || 40;
        var btn = doc.createElement("button"), pos = { x: MARGIN, y: MARGIN }, open = false, drag = null, suppress = false;
        btn.type = "button"; btn.id = "seathb"; btn.className = "seathb";
        btn.setAttribute("aria-label", "Menu"); btn.setAttribute("title", "Menu (drag to move)");
        btn.setAttribute("aria-haspopup", "true"); btn.setAttribute("aria-expanded", "false");
        if (panel && panel.id) btn.setAttribute("aria-controls", panel.id);
        btn.textContent = "☰";
        btn.style.touchAction = "none";
        doc.body.appendChild(btn);
        if (panel) { panel.hidden = true; panel.classList.add("seatpanel"); }

        function vw() { return win.innerWidth || 800; }
        function vh() { return win.innerHeight || 600; }
        function clampPos(p) {
            var w = btn.offsetWidth || size, h = btn.offsetHeight || size;
            return { x: clamp(p.x, 0, Math.max(0, vw() - w)), y: clamp(p.y, 0, Math.max(0, vh() - h)) };
        }
        function place() {
            pos = clampPos(pos);
            btn.style.left = pos.x + "px"; btn.style.top = pos.y + "px";
            if (open) layout();
        }
        // the panel hangs under the button (above it when there is no room below), shifted left/up to stay inside the window
        function layout() {
            if (!panel) return;
            var w = btn.offsetWidth || size, h = btn.offsetHeight || size;
            var pw = panel.offsetWidth || 320, ph = panel.offsetHeight || 200;
            var left = clamp(pos.x, MARGIN, Math.max(MARGIN, vw() - pw - MARGIN));
            var below = pos.y + h + GAP, top = below;
            if (below + ph > vh() - MARGIN && pos.y - GAP - ph >= MARGIN) top = pos.y - GAP - ph;
            panel.style.left = left + "px"; panel.style.top = Math.max(MARGIN, top) + "px";
            panel.style.maxHeight = Math.max(80, vh() - Math.max(MARGIN, top) - MARGIN) + "px";
        }
        function load() {
            if (!store) return;
            try {
                var v = JSON.parse(store.getItem(KEY + kind) || "null");
                if (v && num(v.x) && num(v.y)) pos = { x: v.x, y: v.y };
            } catch (e) { /* a bad value: the default place */ }
        }
        function save() {
            if (!store) return;
            try { store.setItem(KEY + kind, JSON.stringify({ x: Math.round(pos.x), y: Math.round(pos.y) })); } catch (e) { /* no storage */ }
        }

        function setOpen(on, byKeyboard) {
            if (on === open) return;
            open = on;
            btn.setAttribute("aria-expanded", on ? "true" : "false");
            doc.documentElement.classList.toggle("hb-open", on);
            if (panel) { panel.hidden = !on; panel.classList.toggle("open", on); }
            if (on) {
                layout();
                if (byKeyboard && panel && panel.querySelector) { var f = panel.querySelector("button:not([disabled]),input,select"); if (f && f.focus) f.focus(); }
            } else if (opts.returnFocus) {
                try { opts.returnFocus(); } catch (e) { /* no stream yet */ }
            }
            if (opts.onToggle) opts.onToggle(on);
        }

        function stop(ev) { if (ev.stopPropagation) ev.stopPropagation(); }
        btn.addEventListener("pointerdown", function (ev) {
            stop(ev);
            if (ev.button != null && ev.button !== 0) return;
            suppress = false;
            if (ev.preventDefault) ev.preventDefault();                       // a press does not focus the button: the stream keeps the keyboard
            drag = { id: ev.pointerId, sx: ev.clientX, sy: ev.clientY, ox: pos.x, oy: pos.y, moved: false };
            try { btn.setPointerCapture(ev.pointerId); } catch (e) { /* synthetic event */ }
        });
        btn.addEventListener("pointermove", function (ev) {
            stop(ev);
            if (!drag || ev.pointerId !== drag.id) return;
            var dx = ev.clientX - drag.sx, dy = ev.clientY - drag.sy;
            if (!drag.moved && Math.abs(dx) < DRAG_PX && Math.abs(dy) < DRAG_PX) return;
            drag.moved = true;
            pos = clampPos({ x: drag.ox + dx, y: drag.oy + dy });
            btn.style.left = pos.x + "px"; btn.style.top = pos.y + "px";
            if (open) layout();
            if (ev.preventDefault) ev.preventDefault();
        });
        function end(ev) {
            stop(ev);
            if (!drag || (ev.pointerId !== undefined && ev.pointerId !== drag.id)) return;
            var moved = drag.moved;
            try { btn.releasePointerCapture(drag.id); } catch (e) { /* not captured */ }
            drag = null;
            if (moved) { suppress = true; save(); }                           // a drag is not a click
        }
        btn.addEventListener("pointerup", end);
        btn.addEventListener("pointercancel", end);
        btn.addEventListener("click", function (ev) {
            stop(ev);
            if (suppress) { suppress = false; if (ev.preventDefault) ev.preventDefault(); return; }
            setOpen(!open, ev.detail === 0);
        });
        ["mousedown", "mouseup", "touchstart", "touchend", "touchmove", "wheel", "contextmenu", "dblclick"].forEach(function (t) { btn.addEventListener(t, stop); });
        if (panel) ["pointerdown", "pointerup", "mousedown", "mouseup", "click", "touchstart", "touchend", "wheel", "contextmenu", "keydown", "keyup"].forEach(function (t) {
            panel.addEventListener(t, function (ev) { if (t === "keydown" && ev.key === "Escape") return; stop(ev); });
        });

        // closing: Esc, a press outside the button and the panel, and focus moving into the stream (a click in the frame never reaches this document)
        doc.addEventListener("keydown", function (ev) {
            if (open && ev.key === "Escape") { setOpen(false); if (ev.preventDefault) ev.preventDefault(); if (ev.stopPropagation) ev.stopPropagation(); }
        }, true);
        doc.addEventListener("pointerdown", function (ev) {
            if (!open) return;
            var t = ev.target;
            if (t && (t === btn || (btn.contains && btn.contains(t)) || (panel && panel.contains && panel.contains(t)))) return;
            setOpen(false);
        }, true);
        win.addEventListener("blur", function () {
            var a = doc.activeElement;
            if (open && a && a.tagName === "IFRAME") setOpen(false);
        });
        win.addEventListener("resize", place);

        load();
        place();
        return {
            button: btn, panel: panel, kind: kind,
            isOpen: function () { return open; },
            open: function () { setOpen(true); }, close: function () { setOpen(false); },
            toggle: function () { setOpen(!open); },
            position: function () { return { x: pos.x, y: pos.y }; },
            moveTo: function (x, y) { pos = { x: x, y: y }; place(); save(); },
            reclamp: place
        };
    }

    var api = { create: create, KEY: KEY, MARGIN: MARGIN, DRAG_PX: DRAG_PX };
    global.GuacHamburger = api;
    if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
