# The Session form is data

The Session window (type, streaming engine, companion, sign-in, host/port, credentials, resolution, scale, toggles) is declared in
**`schema/session-types.json`** and interpreted by **`sessionform.js`** at page time. Nothing is compiled or generated.
The schema is JSON Schema 2020-12 (`$id` `edy-rdp:schema:session-types`); the UI rules are `x-` extensions. Code that consumes it
carries the marker `edy-rdp:schema session-types`, and the schema's `x-refs` lists those files and functions (a test keeps both in step).

## Shape

- `properties`: the plain JSON Schema of the form's values (enums, defaults).
- `x-fields`: per field, the element `id`, `wrap` (the container hidden/shown), `noteId` (the hint text next to it), `kind`, and `base`:
  the default state of the field for every session type. `x-order` is the evaluation order; a rule may test any earlier field.
- `x-types.<target>`: `label` and `description` (shown in the hint), `kind` (managed / local / remote), `admin`, `x-connection` (port, mode), and
  `fields`: per-field patches over `base`, plus `hint`, a list of `{if, text}` appended to the description (first match wins).
- A **patch** may set `visible`, `applies` (the field is meaningful here), `reason` (why not), `enabled`, `default`, `note`, merge `options`
  (`label`, `disabled`, `reason`, `requires`, `unavailableLabel`), and carry `rules`: `[{"if": {...}, "then": {patch}}]`.
- A **condition** `{key: value | [any of] | {"not": value}}` tests resolved field values, `<field>.applies`, and runtime **facts** (`x-facts`):
  `admin`, `active`, `selkies.installed`, `selkies.usable`, `selkies.why`, `companion.name`, `companion.mapped`.
  Text may name facts: `{selkies.why}`.
- **Static vs runtime**: the schema says what a type allows; an option with `requires: "selkies.usable"` is also disabled (with
  `unavailableLabel`/`unavailableReason`) while the host cannot do it. Facts are supplied by selkies-ui.js (probe) and guac-rdp.js (admin).

The engine: shows/hides wrappers, enables/disables options with the reason (tooltip and text), picks a valid value when the current
one became invalid (the choice you made for a type is remembered per type and returns when it is valid again), and applies
`default` only to fields you have not touched (Port today). Clipboard's per-type default is declared here but applied by
`applyClipboardDefault`, because a choice remembered in localStorage beats it. Connect/Disconnect, the pop-out's Session modal and
the `edy-seat-chosen` sessionStorage key are not part of the form and are untouched.

## Add a session type (edit one file)

1. Add the target to `properties.target.enum` and a block under `x-types` (copy the closest one: `virtual` for a local desktop,
   `remote` for a host you type in). Set `label`, `description`, `kind`, `admin`/`managed`/`remote`/`vnc` and `x-connection`.
2. Say which fields it shows (`authmode`, `host`, `port`, `user`, `pass`), the Guacamole label under `streaming.options.guac.label`,
   and why the companion does not apply (`companion.reason`).
3. Add the matching `<option value="...">` (same label) to `#target` in index.html and the entry to `TARGETS` in guac-rdp.js
   (port, mode, flags). The drift tests (`tests/js/session_form.test.js`) fail until the three agree. Add the new target to the `WANT` table
   in that test.
