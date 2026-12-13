/** Results filters apply only to the retained buffer and keep source values inspectable. */
import assert from "node:assert/strict";
import { after, test } from "node:test";
import React from "react";
import { createServer } from "vite";

const server = await createServer({ server: { middlewareMode: true, hmr: false, ws: false, watch: null } });
after(() => server.close());
const { TrialResults } = await server.ssrLoadModule("/src/features/results/TrialResults.tsx");
const { translate } = await server.ssrLoadModule("/src/i18n.tsx");
const { useResultsFeed, reconcileRuntimeSnapshot } = await server.ssrLoadModule("/src/hooks/useResultsFeed.ts");
const { useProjectedStatus } = await server.ssrLoadModule("/src/hooks/usePoll.ts");
const { useRuntimeConfiguration } = await server.ssrLoadModule("/src/hooks/useRuntimeConfiguration.ts");
const { api } = await server.ssrLoadModule("/src/api/client.ts");
const desktop = await server.ssrLoadModule("/src/platform/index.tsx");
const english = { language: "en", t: (key, params) => translate("en", key, params) };
const trial = (trial_number, changes = {}) => ({ generation: "engine-1", trial_number,
  target_id: 2, event_id: 8, confidence: null, forced: false,
  produced_at: "2026-01-01T00:00:00Z", processing_revision: "revision-1", ...changes });

function elements(tree) {
  if (Array.isArray(tree)) return tree.flatMap(elements);
  return React.isValidElement(tree) ? [tree, ...elements(tree.props.children)] : [];
}
function text(tree) {
  if (Array.isArray(tree)) return tree.map(text).join("");
  if (React.isValidElement(tree)) return text(tree.props.children);
  return tree == null || typeof tree === "boolean" ? "" : String(tree);
}
function rows(tree) {
  return elements(elements(tree).find((item) => item.type === "tbody")).filter((item) => item.type === "tr");
}
function harness(props) {
  const hooks = [];
  let cursor = 0, tree;
  const dispatcher = {
    useContext: () => english,
    useState(initial) {
      const index = cursor++;
      hooks[index] ??= { value: typeof initial === "function" ? initial() : initial };
      return [hooks[index].value, (value) => { hooks[index].value = typeof value === "function" ? value(hooks[index].value) : value; }];
    },
  };
  return {
    render(next = {}) {
      Object.assign(props, next);
      const current = React.__SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED.ReactCurrentDispatcher;
      const previous = current.current;
      current.current = dispatcher; cursor = 0;
      try { tree = TrialResults(props); } finally { current.current = previous; }
      return tree;
    },
    change(label, value) {
      const input = elements(tree).find((item) => item.props["aria-label"] === label);
      assert.ok(input, `Missing ${label}`); input.props.onChange({ target: { value } });
      return this.render();
    },
    clear() {
      const button = elements(tree).find((item) => item.type === "button" && text(item) === "Clear filters");
      assert.ok(button); button.props.onClick(); return this.render();
    },
  };
}

test("confidence preserves missing, zero and source precision instead of rounding", () => {
  const h = harness({ trials: [trial(1), trial(2, { confidence: 0 }), trial(3, { confidence: 0.00004 })] });
  const rendered = rows(h.render());
  assert.equal(rendered.length, 3);
  const confidence = (row) => elements(row).filter((item) => item.type === "td")[3];
  assert.equal(text(confidence(rendered[0])), "0.00004");
  assert.equal(text(confidence(rendered[1])), "0");
  assert.equal(text(confidence(rendered[2])), "—");
});

test("time is converted to UTC with the original timestamp available", () => {
  const original = "2026-01-01T08:30:01.123456+08:00";
  const h = harness({ trials: [trial(1, { produced_at: original })] });
  const tree = h.render();
  assert.match(text(tree), /2026-01-01 00:30:01\.123456/);
  assert.ok(elements(tree).some((item) => item.props.title === original));
  assert.doesNotMatch(text(h.render({ trials: [trial(1, { produced_at: "invalid" })] })), /Invalid Date/);
  assert.doesNotMatch(text(h.render({ trials: [trial(1, { produced_at: "2026-01-01T08:30:01" })] })), /2026-01-01/,
    "A timestamp without a timezone must not be presented as UTC");
});

test("scope explains the retained buffer, generation and newest-first ordering", () => {
  const h = harness({ trials: [trial(1), trial(2)], generation: "engine-1" });
  const tree = h.render();
  assert.match(text(tree), /latest 200/);
  assert.match(text(tree), /not a complete history/);
  assert.match(text(tree), /Generation: engine-1/);
  assert.match(text(tree), /Showing 2 of 2 retained results/);
  assert.deepEqual(rows(tree).map((row) => row.key), ["engine-1:2", "engine-1:1"]);
  const region = elements(tree).find((item) => item.props.role === "region");
  assert.equal(region.props.tabIndex, 0);
});

test("text and forced filters combine, count only visible rows and clear without changing the buffer", () => {
  const data = [trial(1), trial(2, { processing_revision: "revision-2", forced: true }), trial(3, { target_id: 4, forced: true })];
  const h = harness({ trials: data });
  h.render();
  assert.equal(rows(h.change("Search retained results", "revision-2")).length, 1);
  assert.equal(rows(h.change("Forced result filter", "unforced")).length, 0);
  assert.match(text(h.render()), /No retained results match these filters/);
  assert.doesNotMatch(text(h.render()), /No trial results yet/);
  const restored = h.clear();
  assert.equal(rows(restored).length, 3);
  assert.equal(data.length, 3);
  assert.equal(rows(h.change("Search retained results", "   ")).length, 3);
});

test("empty and failed refresh states do not imply historical completeness or fresh data", () => {
  const h = harness({ trials: [], generation: null });
  assert.match(text(h.render()), /No trial results yet/);
  assert.match(text(h.render()), /latest 200/);
  const tree = h.render({ trials: [trial(1)], generation: "engine-1", stale: true });
  assert.match(text(tree), /last successful/);
  assert.equal(rows(tree).length, 1);
});


test("results retain and search both acquisition and processing provenance", () => {
  const h = harness({ trials: [trial(1, { acquisition_revision: "source-A", processing_revision: "processing-A" }), trial(2, { acquisition_revision: "source-B" })] });
  const tree = h.render();
  assert.ok(elements(tree).some((item) => item.props.title === "source-A"));
  assert.ok(elements(tree).some((item) => item.props.title === "processing-A"));
  assert.equal(rows(h.change("Search retained results", "source-A")).length, 1);
});

const feedTrial = (trial_number, generation = "engine-1") => ({
  generation, trial_number, target_id: 2, event_id: 8, confidence: null,
  forced: false, produced_at: "2026-01-01T00:00:00Z", processing_revision: "revision-1",
});
const deferred = () => { let resolve; const promise = new Promise((done) => { resolve = done; }); return { promise, resolve }; };
const flush = async () => { await Promise.resolve(); await Promise.resolve(); };

function feedHarness() {
  const original = { window: globalThis.window, results: api.results, runtimeSnapshot: api.runtimeSnapshot,
    setInterval: globalThis.setInterval, clearInterval: globalThis.clearInterval,
    setTimeout: globalThis.setTimeout, clearTimeout: globalThis.clearTimeout };
  let deliver, interval, reconnect, cleanup;
  globalThis.setInterval = (callback) => { interval = callback; return 1; };
  globalThis.clearInterval = () => {};
  globalThis.setTimeout = (callback) => { reconnect = callback; return 1; };
  globalThis.clearTimeout = () => {};
  globalThis.window = { omnibciDesktop: { subscribeResults(_id, listener) { deliver = listener; return () => {}; } } };
  desktop.setDesktopConnection({ id: "server", kind: "owned", status: "ready" });
  api.runtimeSnapshot = async () => null;
  const values = [], effects = [];
  let cursor = 0;
  const dispatcher = React.__SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED.ReactCurrentDispatcher;
  function render() {
    cursor = 0;
    const previous = dispatcher.current;
    dispatcher.current = {
      useState(initial) {
        const index = cursor++;
        if (!(index in values)) values[index] = typeof initial === "function" ? initial() : initial;
        return [values[index], (value) => { values[index] = typeof value === "function" ? value(values[index]) : value; }];
      },
      useRef(initial) {
        const index = cursor++;
        if (!(index in values)) values[index] = { current: initial };
        return values[index];
      },
      useEffect(effect) { if (!cleanup) effects.push(effect); },
    };
    try { return useResultsFeed(); }
    finally { dispatcher.current = previous; }
  }
  render();
  cleanup = effects[0]();
  return {
    render,
    open: () => deliver({ type: "open" }),
    send: (value) => deliver({ type: "message", data: JSON.stringify(value) }),
    poll: () => interval(),
    reconnect() { deliver({ type: "closed" }); reconnect(); deliver({ type: "open" }); },
    close() {
      cleanup();
      Object.assign(globalThis, { window: original.window, setInterval: original.setInterval,
        clearInterval: original.clearInterval, setTimeout: original.setTimeout, clearTimeout: original.clearTimeout });
      api.results = original.results;
      api.runtimeSnapshot = original.runtimeSnapshot;
    },
  };
}

const runtimeSnap = (revision, overrides = {}) => ({
  instance_id: "inst-1",
  revision,
  engine: { running: false, acquisition_alive: false, processor_alive: false, stimulation_connected: false, actuation_connected: false },
  acquisition: { connected: false, streaming: false, source: null, sample_rate: null, channel_count: null, metadata_available: false, metadata_provenance: null, connection_id: null },
  stimulation: { active: false, connected: false, engine_linked: false, engine_connected: false, process_alive: false, paradigm: null },
  actuation: { active: false, connected: false, engine_linked: false, engine_connected: false, process_alive: false, effector: null, last_fault: null, last_state: null },
  runtime: { running: false, stimulation_state: "stopped", stimulation_session: null, actuation_state: "stopped", actuation_session: null, recovery: {}, accepted: {}, applied: null, generation: "engine-1", operations: {}, errors: {} },
  signal: null,
  ...overrides,
});

test("RuntimeStateChanged push updates live slices immediately without polling", async () => {
  const h = feedHarness();
  api.results = async () => ({ generation: "engine-1", trials: [] });
  api.runtimeSnapshot = async () => runtimeSnap(1);
  try {
    h.open(); await flush();
    const stim = { active: true, connected: true, engine_linked: false, engine_connected: true, process_alive: true, paradigm: "omnibci.classic40_ssvep/default" };
    h.send({ event: "RuntimeStateChanged", data: runtimeSnap(2, { stimulation: stim }) });
    assert.deepEqual(h.render().stimulationStatus, stim);
    assert.equal(h.render().runtimeSnapshot.revision, 2);
  } finally { h.close(); }
});

test("stale GET /api/v1/runtime/snapshot is rejected after a newer RuntimeStateChanged push", async () => {
  const h = feedHarness();
  api.results = async () => ({ generation: "engine-1", trials: [] });
  const slowGet = deferred();
  api.runtimeSnapshot = () => slowGet.promise;
  try {
    h.open();
    // Newer WS push arrives while initial GET is still in flight.
    h.send({
      event: "RuntimeStateChanged",
      data: runtimeSnap(5, { engine: { running: true, acquisition_alive: true, processor_alive: false, stimulation_connected: false, actuation_connected: false } }),
    });
    assert.equal(h.render().runtimeSnapshot.revision, 5);
    assert.equal(h.render().runtimeSnapshot.engine.running, true);

    // Older GET resolves later and must be discarded.
    slowGet.resolve(runtimeSnap(2, { engine: { running: false, acquisition_alive: false, processor_alive: false, stimulation_connected: false, actuation_connected: false } }));
    await flush();
    assert.equal(h.render().runtimeSnapshot.revision, 5);
    assert.equal(h.render().runtimeSnapshot.engine.running, true);

    // Duplicate/older WS push is also discarded.
    h.send({ event: "RuntimeStateChanged", data: runtimeSnap(4) });
    assert.equal(h.render().runtimeSnapshot.revision, 5);
  } finally { h.close(); }
});

test("WS reconnect resyncs /api/v1/runtime/snapshot and rejects pre-reconnect GETs", async () => {
  const h = feedHarness();
  api.results = async () => ({ generation: "engine-1", trials: [] });
  const preReconnectGet = deferred();
  let calls = 0;
  api.runtimeSnapshot = () => {
    calls += 1;
    if (calls === 1) return preReconnectGet.promise;
    return Promise.resolve(runtimeSnap(8, { engine: { running: true, acquisition_alive: false, processor_alive: false, stimulation_connected: false, actuation_connected: false } }));
  };
  try {
    h.open();
    h.reconnect();
    await flush();
    assert.equal(calls, 2);
    assert.equal(h.render().runtimeSnapshot.revision, 8);
    assert.equal(h.render().runtimeSnapshot.engine.running, true);

    // Pre-reconnect GET arriving late with an even higher revision from before reconnect is still dropped.
    preReconnectGet.resolve(runtimeSnap(99, { engine: { running: false, acquisition_alive: false, processor_alive: false, stimulation_connected: false, actuation_connected: false } }));
    await flush();
    assert.equal(h.render().runtimeSnapshot.revision, 8);
    assert.equal(h.render().runtimeSnapshot.engine.running, true);
  } finally { h.close(); }
});

test("instance_id restart resets revision baseline and rejects late GETs from the old instance", async () => {
  const h = feedHarness();
  api.results = async () => ({ generation: "engine-1", trials: [] });
  const oldInstanceGet = deferred();
  let getCount = 0;
  api.runtimeSnapshot = () => {
    getCount += 1;
    if (getCount === 1) return Promise.resolve(runtimeSnap(20, { instance_id: "inst-old" }));
    if (getCount === 2) return oldInstanceGet.promise;
    return Promise.resolve(runtimeSnap(1, { instance_id: "inst-new" }));
  };
  try {
    h.open(); await flush();
    assert.equal(h.render().runtimeSnapshot.instance_id, "inst-old");
    assert.equal(h.render().runtimeSnapshot.revision, 20);
    assert.equal(h.render().instanceVersion, 0);

    // Start an explicit refresh against inst-old that hangs across the server restart.
    const lateRefresh = h.render().refreshRuntimeSnapshot();
    await flush();

    // Server restarts with inst-new and revision 1.
    h.send({ event: "RuntimeStateChanged", data: runtimeSnap(1, { instance_id: "inst-new" }) });
    await flush();
    assert.equal(h.render().runtimeSnapshot.instance_id, "inst-new");
    assert.equal(h.render().runtimeSnapshot.revision, 1);
    assert.equal(h.render().instanceVersion, 1);

    // Late GET from inst-old resolves with revision 21 -> must NOT flip instance_id back!
    oldInstanceGet.resolve(runtimeSnap(21, { instance_id: "inst-old" }));
    await lateRefresh;
    await flush();
    assert.equal(h.render().runtimeSnapshot.instance_id, "inst-new");
    assert.equal(h.render().runtimeSnapshot.revision, 1);

    // Pure reconciler check as well.
    const state = { snapshot: runtimeSnap(1, { instance_id: "inst-new" }), epoch: 1 };
    const rejected = reconcileRuntimeSnapshot(state, runtimeSnap(21, { instance_id: "inst-old" }), "get", 0);
    assert.equal(rejected.accepted, false);
    assert.equal(rejected.next.snapshot.instance_id, "inst-new");
  } finally { h.close(); }
});

test("retired status hooks schedule zero background polling timers", () => {
  const originalTimeout = globalThis.setTimeout;
  const originalInterval = globalThis.setInterval;
  let timers = 0;
  globalThis.setTimeout = () => { timers += 1; return 1; };
  globalThis.setInterval = () => { timers += 1; return 1; };
  const effects = [];
  const refs = [];
  const states = [];
  let s = 0, r = 0;
  const dispatcher = React.__SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED.ReactCurrentDispatcher;
  const previous = dispatcher.current;
  dispatcher.current = {
    useContext: () => english,
    useState(init) { const i = s++; states[i] ??= typeof init === "function" ? init() : init; return [states[i], (v) => { states[i] = v; }]; },
    useRef(init) { return refs[r++] ??= { current: init }; },
    useCallback: (cb) => cb,
    useEffect(fn) { effects.push(fn); },
  };
  try {
    useProjectedStatus({ data: {}, error: null, revision: 1, refresh: async () => ({}) });
    useRuntimeConfiguration({ status: null, error: null, refresh: async () => null });
    for (const effect of effects) effect();
    assert.equal(timers, 0);
  } finally {
    dispatcher.current = previous;
    globalThis.setTimeout = originalTimeout;
    globalThis.setInterval = originalInterval;
  }
});

test("actuation fault and device state pushes update the live feed immediately", async () => {
  const h = feedHarness();
  api.results = async () => ({ generation: "engine-1", trials: [] });
  try {
    h.open(); await flush();
    const stateMsg = {
      event: "ActuationState",
      state: { position: 1.5, armed: true },
      session: "sess-1",
      received_at: "2026-01-01T00:00:00Z",
    };
    const faultMsg = {
      event: "ActuationFault",
      code: "COMMAND_FAILED",
      source: "actuation_subsystem",
      command_id: "cmd-7",
      target_id: 2,
      message: "overload",
      quarantined: true,
      session: "sess-1",
      received_at: "2026-01-01T00:00:01Z",
    };
    h.send(stateMsg);
    h.send(faultMsg);
    assert.deepEqual(h.render().actuationState, stateMsg);
    assert.deepEqual(h.render().actuationFault, faultMsg);
  } finally { h.close(); }
});

test("snapshot and live increments deduplicate without a session", async () => {

  const h = feedHarness();
  api.results = async () => ({ generation: "engine-1", trials: [feedTrial(1)] });
  try {
    h.open(); await flush();
    h.send({ event: "TrialCompleted", ...feedTrial(1) });
    h.send({ event: "TrialCompleted", ...feedTrial(2) });
    assert.equal(h.render().generation, "engine-1");
    assert.deepEqual(h.render().trials.map((item) => item.trial_number), [1, 2]);
    assert.equal(h.render().error, null);
    assert.equal("session" in h.render(), false);
  } finally { h.close(); }
});

test("an in-flight snapshot preserves newer WebSocket increments", async () => {
  const h = feedHarness();
  api.results = async () => ({ generation: "engine-1", trials: [feedTrial(1)] });
  try {
    h.open(); await flush();
    const pending = deferred();
    api.results = () => pending.promise;
    h.poll();
    h.send({ event: "TrialCompleted", ...feedTrial(2) });
    pending.resolve({ generation: "engine-1", trials: [feedTrial(1)] });
    await flush();
    assert.deepEqual(h.render().trials.map((item) => item.trial_number), [1, 2]);
  } finally { h.close(); }
});

test("engine restart clears old results even before the first new trial", async () => {
  const h = feedHarness();
  api.results = async () => ({ generation: "engine-1", trials: [feedTrial(1)] });
  try {
    h.open(); await flush();
    api.results = async () => ({ generation: "engine-2", trials: [] });
    h.poll(); await flush();
    assert.equal(h.render().generation, "engine-2");
    assert.deepEqual(h.render().trials, []);
    h.send({ event: "TrialCompleted", ...feedTrial(2, "engine-1") });
    await flush();
    assert.equal(h.render().generation, "engine-2");
    assert.deepEqual(h.render().trials, []);
    h.send({ event: "TrialCompleted", ...feedTrial(1, "engine-2") });
    assert.equal(h.render().trials[0].generation, "engine-2");
  } finally { h.close(); }
});

test("new generation messages reconcile from the authoritative snapshot", async () => {
  const h = feedHarness();
  api.results = async () => ({ generation: "engine-1", trials: [] });
  try {
    h.open(); await flush();
    api.results = async () => ({ generation: "engine-2", trials: [feedTrial(1, "engine-2")] });
    h.send({ event: "TrialCompleted", ...feedTrial(1, "engine-2") });
    await flush();
    assert.deepEqual(h.render().trials, [feedTrial(1, "engine-2")]);
  } finally { h.close(); }
});

test("reconnect backfills missed trials and rejects older snapshot responses", async () => {
  const h = feedHarness();
  const old = deferred();
  api.results = () => old.promise;
  try {
    h.open();
    api.results = async () => ({ generation: "engine-2", trials: [feedTrial(1, "engine-2"), feedTrial(2, "engine-2")] });
    h.reconnect(); await flush();
    old.resolve({ generation: "engine-1", trials: [feedTrial(1)] });
    await flush();
    assert.equal(h.render().generation, "engine-2");
    assert.deepEqual(h.render().trials.map((item) => item.trial_number), [1, 2]);
  } finally { h.close(); }
});

test("failed snapshots preserve visible trials and expose the failure", async () => {
  const h = feedHarness();
  api.results = async () => ({ generation: "engine-1", trials: [feedTrial(1)] });
  try {
    h.open(); await flush();
    api.results = async () => { throw new Error("Results are unavailable"); };
    h.poll(); await flush();
    assert.equal(h.render().trials.length, 1);
    assert.equal(h.render().error, "Results are unavailable");
  } finally { h.close(); }
});

test("the live view retains only the latest 200 trials", async () => {
  const h = feedHarness();
  api.results = async () => ({ generation: "engine-1", trials: Array.from({ length: 200 }, (_, index) => feedTrial(index + 1)) });
  try {
    h.open(); await flush();
    h.send({ event: "TrialCompleted", ...feedTrial(201) });
    assert.equal(h.render().trials.length, 200);
    assert.equal(h.render().trials[0].trial_number, 2);
    assert.equal(h.render().trials.at(-1).trial_number, 201);
  } finally { h.close(); }
});
