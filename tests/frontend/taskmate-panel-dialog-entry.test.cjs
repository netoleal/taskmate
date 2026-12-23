const assert = require("node:assert/strict");
const { test } = require("node:test");
const { readFileSync } = require("node:fs");
const path = require("node:path");

const { loadCard } = require("./harness.cjs");

const { get } = loadCard("taskmate-panel.js");
const TaskMatePanel = get("taskmate-panel");
const SRC = readFileSync(path.join(__dirname, "../../custom_components/taskmate/www/taskmate-panel.js"), "utf8");

// Editors animate in only when they first appear, not on every redraw (#974).

function zoneWithScrim() {
  const classes = new Set(["tm-scrim"]);
  const scrim = { classList: { add: c => classes.add(c), contains: c => classes.has(c) } };
  return { zone: { querySelector: sel => (sel === ".tm-scrim" ? scrim : null) }, classes };
}

test("a dialog that has just appeared is marked as entering", () => {
  const p = Object.create(TaskMatePanel.prototype);
  const { zone, classes } = zoneWithScrim();
  p._markDialogEntry(zone, false);
  assert.ok(classes.has("tm-enter"));
});

test("redrawing a dialog that was already open does not animate it again", () => {
  const p = Object.create(TaskMatePanel.prototype);
  const { zone, classes } = zoneWithScrim();
  p._markDialogEntry(zone, true);
  assert.ok(!classes.has("tm-enter"));
});

test("a zone without a dialog is left alone", () => {
  const p = Object.create(TaskMatePanel.prototype);
  assert.doesNotThrow(() => p._markDialogEntry({ querySelector: () => null }, false));
});

test("the opening animations only run under .tm-enter", () => {
  for (const name of ["tm-scrim-in", "tm-dialog-in", "tm-drawer-in"]) {
    const uses = [...SRC.matchAll(new RegExp(`([^{}]*)\\{[^{}]*animation:\\s*${name}\\b`, "g"))].map(m => m[1].trim());
    assert.ok(uses.length > 0, `${name} is used somewhere`);
    for (const selector of uses) assert.match(selector, /\.tm-enter/, `${name} runs outside .tm-enter: ${selector}`);
  }
});

test("the penalty dialog does not promise the base deduction when the preview differs", () => {
  const p = Object.create(TaskMatePanel.prototype);
  const translations = JSON.parse(readFileSync(path.join(__dirname, "../../custom_components/taskmate/www/locales/en.json")));
  p._t = (key, vars = {}) => (translations[key] || key).replace(/\{(\w+)\}/g, (_, name) => vars[name]);
  p._fmtNum = String;
  p._esc = String;
  p._dialogShell = (title, body) => body;
  p._dialog = { data: { item: { id: "p1", name: "Penalty", points: 10, progression_enabled: true } } };
  p._state = { children: [{ id: "c1", name: "Child", penalty_previews: [{ penalty_id: "p1", next_points: 13 }] }] };

  const html = p._renderApplyDialog("penalty");
  assert.doesNotMatch(html, /will deduct 10 points/);
  assert.match(html, /13/);
});

test("the penalty dialog localizes the warning-only quote", () => {
  const p = Object.create(TaskMatePanel.prototype);
  p._t = key => key === "panel.health_sev_warning" ? "Aviso" : key;
  p._fmtNum = String;
  p._esc = String;
  p._dialogShell = (title, body) => body;
  p._dialog = { data: { item: { id: "p1", name: "Penalty", points: 10 } } };
  p._state = { children: [{ id: "c1", name: "Child", penalty_previews: [{ penalty_id: "p1", next_points: 10, warning_only: true }] }] };

  assert.match(p._renderApplyDialog("penalty"), /Aviso/);
});

test("the penalty dialog refreshes the quote before opening", async () => {
  const p = Object.create(TaskMatePanel.prototype);
  p._state = {
    penalties: [{ id: "p1", name: "Old", points: 10 }],
    children: [{ id: "c1", penalty_previews: [{ penalty_id: "p1", next_points: 10 }] }],
  };
  p._hass = { callWS: async () => ({
    penalties: [{ id: "p1", name: "New", points: 10 }],
    children: [{ id: "c1", penalty_previews: [{ penalty_id: "p1", next_points: 13 }] }],
  }) };
  p._openDialog = dialog => { p._dialog = dialog; };

  await p._openApplyDialog("penalty", "p1");

  assert.equal(p._dialog.data.item.name, "New");
  assert.equal(p._state.children[0].penalty_previews[0].next_points, 13);
});

test("the last penalty chosen wins when requests finish out of order", async () => {
  const p = Object.create(TaskMatePanel.prototype);
  const snapshot = { penalties: [{ id: "a", name: "A" }, { id: "b", name: "B" }], children: [] };
  const pending = [];
  p._state = snapshot;
  p._dialog = null;
  p._hass = { callWS: () => new Promise(resolve => pending.push(resolve)) };
  p._render = () => {};
  const first = p._openApplyDialog("penalty", "a");
  const second = p._openApplyDialog("penalty", "b");

  pending[1](snapshot);
  await second;
  pending[0](snapshot);
  await first;

  assert.equal(p._dialog.data.id, "b");
});

test("navigating away cancels a pending penalty dialog", async () => {
  const p = Object.create(TaskMatePanel.prototype);
  const snapshot = { penalties: [{ id: "a", name: "A" }], children: [] };
  let resolve;
  p._state = snapshot;
  p._dialog = null;
  p._hass = { callWS: () => new Promise(done => { resolve = done; }) };
  p._render = () => {};
  const opening = p._openApplyDialog("penalty", "a");

  p._leaveDialogForNav();
  resolve(snapshot);
  await opening;

  assert.equal(p._dialog, null);
});

test("the penalty dialog shows the ordinary cost without a preview", () => {
  const p = Object.create(TaskMatePanel.prototype);
  p._t = key => key;
  p._fmtNum = String;
  p._esc = String;
  p._dialogShell = (title, body) => body;
  p._dialog = { data: { item: { id: "p1", name: "Penalty", points: 10 } } };
  p._state = { children: [{ id: "c1", name: "Child" }] };

  assert.match(p._renderApplyDialog("penalty"), /10/);
});

test("a changed penalty quote is shown again before applying", async () => {
  const p = Object.create(TaskMatePanel.prototype);
  const item = { id: "p1", name: "Penalty", points: 10 };
  p._state = { penalties: [item], children: [{ id: "c1", penalty_previews: [{ penalty_id: "p1", next_points: 13, warning_only: false }] }] };
  p._dialog = { kind: "apply-penalty", data: { id: "p1", item } };
  p._dialogInitialHash = p._hashDialog();
  p._hass = { callWS: async () => ({
    penalties: [{ ...item, points: 11 }], children: [{ id: "c1", penalty_previews: [{ penalty_id: "p1", next_points: 11, warning_only: false }] }],
  }) };
  let applied = false;
  p._callWS = async () => { applied = true; return { ok: true }; };
  p._render = () => {};
  p._showToast = () => {};
  p._t = key => key;

  await p._doApplyPenBon("penalty", "p1", "c1");

  assert.equal(applied, false);
  assert.equal(p._state.children[0].penalty_previews[0].next_points, 11);
  assert.equal(p._hashDialog(), p._dialogInitialHash);
});

test("changing the progression window immediately shows or hides its hours field", () => {
  const p = Object.create(TaskMatePanel.prototype);
  p._t = key => key;
  p._esc = String;
  p._dialogShell = (title, body) => body;
  p._state = { children: [], chores: [] };
  p._dialog = {
    kind: "penalty",
    mode: "edit",
    data: { name: "Penalty", points: 10, progression_enabled: true, progression_window_type: "daily" },
  };
  let html = p._renderPenBonDialog("penalty");
  p._render = () => { html = p._renderPenBonDialog("penalty"); };
  const selectWindow = value => {
    const select = html.match(/<select\b[^>]*data-field="progression_window_type"[^>]*>/)[0];
    const dataset = { field: "progression_window_type" };
    if (select.includes('data-rerender="true"')) dataset.rerender = "true";
    p._onChange({ target: { dataset, value } });
  };

  assert.doesNotMatch(html, /data-field="progression_window_hours"/);
  selectWindow("rolling");
  assert.match(html, /data-field="progression_window_hours"/);
  p._onChange({ target: { dataset: { field: "progression_window_hours" }, type: "number", value: "36" } });
  selectWindow("daily");
  assert.doesNotMatch(html, /data-field="progression_window_hours"/);
  selectWindow("rolling");
  assert.match(html, /data-field="progression_window_hours"[^>]*value="36"/s);
});
