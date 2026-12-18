# Input capture: Esc, pointer lock, fullscreen and Keyboard Lock

Owner rule (2026-12-18): while the mouse is captured a **short Esc goes to the remote application**; **holding Esc 4 s releases the
mouse and nothing else**; **holding 6 s also leaves fullscreen**; a small toast above the stream says so on every Esc press, with the
values that really apply in that browser and window. Both values are constants (not session settings: one product-wide rule, no
per-session meaning): `esc_release_mouse_ms = 4000` (`ESC_RELEASE_MOUSE_MS`) and `esc_exit_fullscreen_ms = 6000`
(`ESC_EXIT_FULLSCREEN_MS`) in `guac-rdp.js` (Guacamole page) and `selkies/selkies-shell.js` (Selkies frame; the page hands the values to the
frame in the `esc-policy` message). Chromium's own value is `CHROMIUM_ESC_HOLD_MS = 1500`.

## What is browser-controlled (read this first)

Verified against the Chromium source (`chrome/browser/ui/exclusive_access/exclusive_access_manager.cc` and `keyboard_lock_controller.cc`,
read 2026-12-18; constant `kHoldEscapeTime = base::Milliseconds(1500)` in both):

* **Key events never get a say first.** The browser's exclusive-access code sees Esc *before* the page. Without Keyboard Lock for Esc, a
  pointer-locked or fullscreen page does not even receive the Esc keydown: one Esc and the browser leaves fullscreen and drops the lock
  (it also starts a short re-lock cooldown). No page code can delay that. A short Esc therefore **cannot** reach the remote in these windows.
* **With `navigator.keyboard.lock(["Escape"])` (only effective in fullscreen; Chromium only; only for a top-level window, so a pop-out)**
  the key is delivered to the page and the browser instead runs its own **press-and-hold: 1.5 s** (not 2 s). When it fires it unlocks the
  keyboard, **leaves fullscreen and drops the pointer lock in the same step** (`KeyboardLockController::HandleUserHeldEscape` plus
  `PointerLockController::HandleUserHeldEscape`). The hold is not configurable and not cancellable from the page (its timer stops on the
  native key-up only).
* **Consequence: 4 s / 6 s are not reachable in Chrome/Edge.** With the Esc lock the browser exits at 1.5 s, before our 4 s; without it
  the exit is instant. There is no Keyboard Lock arrangement that gives "release the mouse alone at 4 s, leave fullscreen at 6 s": keeping the
  lock off Esc gives an instant exit (and no short Esc to the remote), keeping it on gives the 1.5 s combined exit. We keep the lock on
  (a short Esc still reaches the remote app, which is the point of the rule) and **tell the truth in the toast**. Our 4 s / 6 s ladder is
  fully implemented and runs wherever Esc is delivered to the page without a browser hold shorter than ours (a Chromium-based host that does
  not run Chrome's exclusive-access UI, a future browser change, or a larger measured value); the browser always wins when it is shorter.
* **Firefox, Safari, and any window without Keyboard Lock** (a windowed pop-out, the in-page view inside Cockpit's iframe, Keyboard Lock
  refused): Esc releases the pointer lock **at once**, and leaves fullscreen at once. There is no hold; the toast does not promise one.

## The audit: every place Esc releases the mouse or leaves fullscreen

| # | Where | Mechanism | Before | After |
|---|---|---|---|---|
| 1 | Browser, any context, no Esc lock | native Esc handling (pointer lock exit, fullscreen exit) | releases lock / leaves fullscreen on the first Esc, page never sees the key | same (browser-controlled). New: after the fact the toast says "Esc released the mouse (browser)" when the lock vanished by itself while the window had focus |
| 2 | Browser, pop-out fullscreen + `keyboard.lock(["Escape"])` (Chromium) | Chromium press-and-hold, 1.5 s | exits fullscreen and drops the lock at 1.5 s; our own 1.5 s timer raced it | same 1.5 s (browser-controlled, not changeable). Toast: "Hold Esc ~1.5 s to release the mouse and leave fullscreen (browser-controlled)"; the measured value is remembered (`localStorage edyEscForcedMs`) and shown from then on |
| 3 | `guac-rdp.js` Esc hold (Guacamole) | `createEscHold` -> `guacReleaseCapture()` at 1.5 s: exit pointer lock AND `keyboard.unlock()` | released at 1.5 s; the keyboard unlock turned the next key-repeat into the browser's instant fullscreen exit | `createEscLadder`: 4 s `escReleaseMouse` (pointer lock only), 6 s `escExitFullscreen` (`document.exitFullscreen`). The Esc keyboard unlock waits for the key up so the 4 s release cannot become a fullscreen exit |
| 4 | `guac-rdp.js` `onFs` (fullscreenchange) | leaving fullscreen by any route releases the capture (`guacReleaseCapture`) | same | same (drops capture, unlocks keyboard, hides the toast, learns the browser's hold if Esc was down) |
| 5 | `guac-rdp.js` Release capture button / session end | `guacReleaseCapture()` | same | same (marked as our own release, so it is not reported as "the browser released it") |
| 6 | `selkies-shell.js` frame Esc hold | `createEscHold(1500)` -> `releaseMouse()` + `esc-hold` event (page unlocked Esc at once) | released at 1.5 s | ladder: 4 s `releaseMouse()` only, 6 s `esc-exit-fs` event (the page calls `exitFs`; the frame cannot exit fullscreen of the top document). `released` (the page's Esc unlock) waits for the key up |
| 7 | `selkies-shell.js` `fullscreen` command off | `releaseMouse()` + `keyUnlock()` | same | same |
| 8 | `selkies-ui.js` `released` / `esc-hold` events | `cap.keyUnlock()` | on pointer release | same, plus an `esc-policy` update to the frame (lock off) |
| 9 | Selkies client gaming mode (`_escapeHatch`, Ctrl+Shift+G / X) | three Esc presses within 1 s call `toggleGamingMode()` (exit fullscreen + pointer lock) | in the client bundle | **unchanged**: not our capture path (our Capture mouse / auto-grab never enter gaming mode), it is the client's own "three taps" hatch, and the client's `keyboard.lock()` is refused inside the sandboxed frame. Worth a separate decision if gaming mode is ever exposed |
| 10 | Selkies client `_onFullscreenChange` | leaving fullscreen exits the client's own pointer lock | same | unchanged |
| 11 | `hamburger.js` Esc | closes the menu panel only; the keydown is stopped inside the panel | same | unchanged (never touches pointer lock or fullscreen; the mouse is not captured while the panel is in use) |
| 12 | Native `<dialog>` (Session card etc.) | the browser's Esc closes a modal dialog | same | unchanged; the Esc toast is reparented into an open dialog so it stays visible |
| 13 | Special keys toggle (`applySpecialKeys`) | `keyboard.lock()` for ALL keys, fullscreen | Esc is locked too: Chromium's 1.5 s hold applies | same; with Special keys on and no capture the toast shows the fullscreen hold ("Hold Esc ~1.5 s to leave fullscreen (browser)") |

## Per context: what Esc does

| Context | Esc, short | Esc held | Toast text (real values) |
|---|---|---|---|
| Pop-out, fullscreen, mouse captured, Keyboard Lock granted (Chrome/Edge) | goes to the remote app | browser: ~1.5 s leaves fullscreen **and** releases the mouse (browser-controlled). Ours (4 s / 6 s) only if the browser's hold is longer | "Hold Esc ~1.5 s to release the mouse and leave fullscreen (browser-controlled)"; once the browser's value is not shorter: "Hold Esc 4 s to release the mouse · 6 s to leave fullscreen" |
| Pop-out, fullscreen, Special keys on, not captured | goes to the remote | browser ~1.5 s leaves fullscreen | "Hold Esc ~1.5 s to leave fullscreen (browser)" |
| Pop-out, windowed, mouse captured (no lock possible: Keyboard Lock only works in fullscreen) | never reaches the page: the browser releases the mouse at once | n/a | after the fact: "Esc released the mouse (browser) — go fullscreen in a pop-out to hold Esc instead" (Chromium) |
| Pop-out in Firefox / Safari (no Keyboard Lock) | browser releases / leaves fullscreen at once | n/a | "Esc released the mouse (browser) — use Chrome (fullscreen pop-out) to hold Esc instead" (capture toast: "press Esc to release the mouse") |
| In-page view inside Cockpit's iframe (Keyboard Lock refused) | browser releases at once | n/a | as the windowed pop-out row on Chromium, as the Firefox / Safari row elsewhere |

Selkies pop-outs: the **toast is drawn inside the frame** (top centre of the stream, `pointer-events:none`, never focused) because that
is where the keys land; Guacamole draws `#esc-toast` in the page just above the display (over its top edge when there is no room). The
Esc lock itself belongs to the top document (Keyboard Lock is refused in the sandboxed frame): the page reports its result to the frame
(`esc-policy`: lock yes/no, the browser's hold if known, our two times, and `tip`, the advice for an instant release). Known gap: a Selkies pop-out that is fullscreen but not captured
shows no toast (the frame has no lock information then); the capture toast on lock is unchanged.

## Detecting the browser's value at runtime

`escLearnForced` (Guacamole page): when the browser leaves fullscreen while Esc is still down, the Esc lock was on and the window was
fullscreen at key down, the time since the keydown is the browser's own hold. It is accepted between 300 ms and 4 s (rounded to 50 ms),
kept in `localStorage` (`edyEscForcedMs`) and used in every later toast (also handed to the Selkies frame). Until then the Chromium
default 1500 ms is shown when the lock is on. A browser that gives a longer hold than ours (or none) shows our 4 s / 6 s.

## Tests

* `tests/js/fullscreen_capture.test.js`: the ladder (short press, 4 s mouse only, 6 s fullscreen, key up cancels, late timer, page and frame
  copies), the toast text for every context (our values, browser shorter, between, longer, no lock), page/frame text parity, wiring checks.
* `tests/selkies-popout/esc-toast.js` (headless Chromium, no Selkies server, manual): the real frame shell with simulated pointer lock:
  toast text, short press, 4 s release without a fullscreen request, `released` waiting for key up, 6 s `esc-exit-fs`, browser-limited toast.
  **Not exercised anywhere automated:** Chromium's own Esc handling (CDP key events bypass it), so the 1.5 s is from the source, not measured.
