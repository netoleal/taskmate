// Bonuses / penalties header count (v7.7.1 recheck).
//
// The count beside the manage button was stretched to the button's 36px height
// with the number stuck at the top. It is a centred pill now, in classic and in
// the designed styles' coloured header (where it used to be a bare subline).

const assert = require("node:assert/strict");
const { test } = require("node:test");

const { loadCard, render } = require("./harness.cjs");

const OVERVIEW = "sensor.taskmate_overview";

function incentiveCard(config) {
  const tag = "taskmate-bonuses-card";
  const loaded = loadCard("taskmate-incentive-card.js", {
    transform: (src) => src.replace("export function createIncentiveCard", "function createIncentiveCard")
      + `\ncreateIncentiveCard({ tag: "${tag}", kind: "bonus", idKey: "bonus_id", i18n: "bonuses", attr: "bonuses",`
      + ` icon: "mdi:star", headerIcon: "mdi:star", applyIcon: "mdi:plus", sign: "+", dpts: (n) => "+" + n,`
      + ` accent: "#2e7d32", designHd: "#2e7d32", designIcons: {}, cardName: "x", cardDesc: "x", bannerName: "X", bannerColor: "#000" });`,
    sandbox: { console: { info() {}, log() {}, warn() {}, error() {} } },
  });
  const Card = loaded.get(tag);
  const card = new Card();
  card.setConfig({ entity: OVERVIEW, ...config });
  card.hass = {
    language: "en", user: { is_admin: true },
    states: { [OVERVIEW]: { state: "ok", attributes: {
      children: [{ id: "k1", name: "Ella" }],
      bonuses: [{ id: "a", name: "Helped out", points: 5 }, { id: "b", name: "Kind", points: 3 }],
    } } },
  };
  return { card, Card };
}

test("classic: the count is a centred pill and the header row centres it", () => {
  const { card, Card } = incentiveCard({});
  assert.match(render(card.render()).markup, /<span class="bonus-count">2<\/span>/);
  const css = render(Card.styles).markup;
  assert.match(css, /\.header-actions \{ display: flex; align-items: center;/);
  const pill = css.slice(css.indexOf(".bonus-count {"), css.indexOf("}", css.indexOf(".bonus-count {")));
  assert.match(pill, /display: inline-flex; align-items: center; justify-content: center;/);
  assert.match(pill, /height: 28px/);
  assert.match(pill, /line-height: 1/);
});

for (const design of ["playroom", "console", "cleanpro", "accessible", "graphite"]) {
  test(`${design}: the count is its own pill in the header, not a line under the title`, () => {
    const { card, Card } = incentiveCard({ card_design: design });
    const markup = render(card.render()).markup;
    assert.match(markup, /<span class="inc-cnt">2<\/span>/);
    assert.doesNotMatch(markup, /<small>2<\/small>/);
    assert.match(render(Card.styles).markup, /\.tmd-hd \.inc-cnt \{[^}]*display: inline-flex; align-items: center; justify-content: center;/);
  });
}

const DESIGNS = ["classic", "playroom", "console", "cleanpro", "accessible", "graphite"];
const MESS = { id: "p1", name: "Mess", points: 10, warn_first: true };

function penaltyCard({ config, penalty = MESS, preview, callService } = {}) {
  const tag = "taskmate-penalties-test-card";
  const loaded = loadCard("taskmate-incentive-card.js", {
    transform: (src) => src.replace("export function createIncentiveCard", "function createIncentiveCard")
      + `\ncreateIncentiveCard({ tag: "${tag}", kind: "penalty", idKey: "penalty_id", i18n: "penalties", attr: "penalties",`
      + ` icon: "mdi:alert", headerIcon: "mdi:alert", applyIcon: "mdi:minus", sign: "", dpts: (n) => "-" + n,`
      + ` accent: "#000", accentDark: "#111", designHd: "#000", designIcons: {}, cardName: "x", cardDesc: "x", bannerName: "X", bannerColor: "#000" });`,
    sandbox: { console: { info() {}, log() {}, warn() {}, error() {} } },
  });
  const Card = loaded.get(tag);
  const card = new Card();
  card.setConfig({ entity: OVERVIEW, ...config });
  const calls = [];
  card.hass = {
    language: "en", user: { is_admin: true },
    // The payload is built inside the vm sandbox: copy it so deepEqual matches.
    callService: callService || (async (domain, service, data) => { calls.push([domain, service, { ...data }]); }),
    states: { [OVERVIEW]: { state: "ok", attributes: {
      children: [{ id: "k1", name: "Ella", penalty_previews: preview ? [{ penalty_id: "p1", ...preview }] : [] }],
      penalties: [penalty],
    } } },
  };
  const toasts = [];
  card._showToast = (message) => { toasts.push(message); };
  card.shadowRoot = { querySelector: () => null };
  return { card, Card, calls, toasts };
}

const PAYLOAD = { penalty_id: "p1", child_id: "k1" };

for (const warning_only of [true, false]) {
  for (const design of DESIGNS) {
    test(`${design}: a penalty with a warning asks first (warning_only ${warning_only})`, async () => {
      const { card, calls } = penaltyCard({ config: { card_design: design }, preview: { next_points: 13, warning_only } });
      assert.doesNotMatch(render(card.render()).markup, /role="dialog"/);
      await card._applyBonus(MESS);
      assert.equal(calls.length, 0);
      const { markup } = render(card.render());
      const dialog = markup.slice(markup.indexOf('class="tm-ask-overlay"'));
      assert.match(dialog, /role="dialog" aria-modal="true"\s+aria-label="Mess"/);
      assert.match(dialog, /-13 /);
      assert.match(dialog, /from Ella/);
      assert.match(dialog, /--bonus-green: #000; --bonus-green-dark: #111/);
    });
  }
}

for (const [button, warning, expectedToast] of [
  ["Give a warning", true, "Warning: Mess"],
  ["Apply penalty", false, "Penalty processed"],
]) {
  test(`the "${button}" button sends warning: ${warning}`, async () => {
    const { card, calls, toasts } = penaltyCard();
    await card._applyBonus(MESS);
    await render(card.render()).controls.find((c) => c.text === button).click();
    assert.deepEqual(calls, [["taskmate", "apply_penalty", { ...PAYLOAD, warning }]]);
    assert.deepEqual(toasts, [expectedToast]);
    assert.equal(card._askWarning, null);
  });
}

for (const [how, find] of [
  ["Cancel", (c) => c.text === "Cancel"],
  ["the backdrop", (c) => c.attrs.includes("tm-ask-overlay")],
]) {
  test(`${how} closes the dialog and applies nothing`, async () => {
    const { card, calls, toasts } = penaltyCard();
    await card._applyBonus(MESS);
    await render(card.render()).controls.find(find).click();
    assert.equal(card._askWarning, null);
    assert.equal(calls.length, 0);
    assert.equal(toasts.length, 0);
  });
}

test("a click inside the sheet does not reach the backdrop", async () => {
  const { card } = penaltyCard();
  await card._applyBonus(MESS);
  let stopped = false;
  await render(card.render()).controls.find((c) => c.attrs.includes('role="dialog"'))
    .click({ stopPropagation: () => { stopped = true; } });
  assert.equal(stopped, true);
  assert.equal(card._askWarning, MESS);
});

test("the question is reactive and dropped when the child changes", async () => {
  const { card, Card } = penaltyCard();
  assert.ok(Card.properties._askWarning);
  await card._applyBonus(MESS);
  card._selectChild("k1");
  assert.equal(card._askWarning, null);
});

test("a penalty without a warning applies in one tap without claiming a debit", async () => {
  const penalty = { id: "p1", name: "Mess", points: 10 };
  const { card, calls, toasts } = penaltyCard({ penalty, preview: { next_points: 13 } });
  await card._applyBonus(penalty);
  assert.deepEqual(calls, [["taskmate", "apply_penalty", PAYLOAD]]);
  assert.deepEqual(toasts, ["Penalty processed"]);
});

test("a failed call after the choice shows the failure toast", async () => {
  const { card, toasts } = penaltyCard({ callService: async () => { throw new Error("no"); } });
  await card._applyBonus(MESS, true);
  assert.deepEqual(toasts, ["Failed to apply penalty"]);
});

for (const design of DESIGNS) {
  for (const warning_only of [true, false]) {
    test(`${design}: the row shows the plain penalty and its next cost (warning_only ${warning_only})`, () => {
      const { card } = penaltyCard({ config: { card_design: design }, preview: { next_points: 13, warning_only } });
      const markup = render(card.render()).markup;
      assert.equal(markup.match(/class="(?:bonus|d|d-cn|d-cp)-name">([^<]*)</)[1], "Mess");
      assert.equal(markup.match(/class="(?:points-value|d-pts|num d-cn-pts|num d-cp-pts)">([^<]*)</)[1],
        design === "classic" ? "13" : "-13");
    });
  }
}

test("only the real penalty is a filled button", async () => {
  const { card, Card } = penaltyCard();
  await card._applyBonus(MESS);
  const { controls } = render(card.render());
  assert.match(controls.find((c) => c.text === "Give a warning").attrs, /class="btn-save tm-ask-warn"/);
  assert.match(controls.find((c) => c.text === "Apply penalty").attrs, /class="btn-save"/);
  const css = render(Card.styles).markup;
  assert.match(css, /\.btn-save\.tm-ask-warn \{ background: transparent; color: var\(--bonus-green\); border: 1px solid var\(--bonus-green\); \}/);
  assert.match(css, /\.btn-save\.tm-ask-warn:hover \{ background: color-mix\(in srgb, var\(--bonus-green\) 12%, transparent\); \}/);
});

for (const [why, penalties] of [
  ["is deleted", []],
  ["loses its warning", [{ ...MESS, warn_first: false }]],
]) {
  test(`the dialog disappears when the penalty ${why}`, async () => {
    const { card } = penaltyCard();
    await card._applyBonus(MESS);
    card.hass.states[OVERVIEW].attributes.penalties = penalties;
    assert.doesNotMatch(render(card.render()).markup, /role="dialog"/);
  });
}

test("the open dialog shows the penalty's current name and cost", async () => {
  const { card } = penaltyCard();
  await card._applyBonus(MESS);
  card.hass.states[OVERVIEW].attributes.penalties = [{ ...MESS, name: "Big mess", points: 20 }];
  const { markup } = render(card.render());
  const dialog = markup.slice(markup.indexOf('class="tm-ask-overlay"'));
  assert.match(dialog, /aria-label="Big mess"/);
  assert.match(dialog, /-20 /);
});

for (const [key, stillOpen] of [["Escape", false], ["a", true]]) {
  test(`pressing ${key} in the dialog ${stillOpen ? "keeps it open" : "closes it"} and sends nothing`, async () => {
    const { card, calls } = penaltyCard();
    await card._applyBonus(MESS);
    const overlay = card._renderWarningChoice();
    overlay.values[overlay.strings.findIndex((part) => part.endsWith("@keydown="))]({ key });
    assert.equal(card._askWarning !== null, stillOpen);
    assert.equal(calls.length, 0);
  });
}

test("a click on the dialog's text keeps focus inside, so Escape still closes it", async () => {
  const { card } = penaltyCard();
  await card._applyBonus(MESS);
  const sheet = render(card.render()).controls.find((c) => c.attrs.includes('role="dialog"'));
  assert.match(sheet.attrs, /tabindex="-1"/);
});

test("opening the dialog focuses Cancel once it has rendered", async () => {
  const { card } = penaltyCard();
  const log = [];
  card.updateComplete = Promise.resolve().then(() => log.push("rendered"));
  card.shadowRoot = { querySelector: (selector) => ({ focus: () => log.push(selector) }) };
  await card._applyBonus(MESS);
  assert.deepEqual(log, ["rendered", ".tm-ask-overlay .btn-cancel"]);
});
