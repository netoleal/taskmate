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
