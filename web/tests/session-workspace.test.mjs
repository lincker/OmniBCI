/** Verify Session workspace SSR rendering, Engine container, and legacy route mapping. */
import assert from "node:assert/strict";
import { after, test } from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";

const server = await createServer({ server: { middlewareMode: true, hmr: false, ws: false, watch: null } });
after(() => server.close());

const { parseHashRoute, formatHashRoute } = await server.ssrLoadModule("/src/app/routes.ts");
const { I18nProvider, translate } = await server.ssrLoadModule("/src/i18n.tsx");
const { default: App } = await server.ssrLoadModule("/src/App.tsx");
const { PipelineNodeCard } = await server.ssrLoadModule("/src/features/session/PipelineNodeCard.tsx");
const { deriveModuleState } = await server.ssrLoadModule("/src/domain/module-state.ts");
const { derivePipelineOverview } = await server.ssrLoadModule("/src/domain/pipeline.ts");
const { SignalPreviewCard } = await server.ssrLoadModule("/src/features/session/SignalPreviewCard.tsx");
const { api } = await server.ssrLoadModule("/src/api/client.ts");

test("hash router maps legacy Setup and Run bookmarks into Session workspace and drawer", () => {
  assert.deepEqual(parseHashRoute(""), { space: "session", drawer: null, settingsPage: "general" });
  assert.deepEqual(parseHashRoute("#run"), { space: "session", drawer: null, settingsPage: "general" });
  assert.deepEqual(parseHashRoute("#session"), { space: "session", drawer: null, settingsPage: "general" });
  assert.deepEqual(parseHashRoute("#acquisition"), { space: "session", drawer: "acquisition", settingsPage: "general" });
  assert.deepEqual(parseHashRoute("#processing"), { space: "session", drawer: "processing", settingsPage: "general" });
  assert.deepEqual(parseHashRoute("#stimulation"), { space: "session", drawer: "stimulation", settingsPage: "general" });
  assert.deepEqual(parseHashRoute("#actuation"), { space: "session", drawer: "actuation", settingsPage: "general" });
  assert.deepEqual(parseHashRoute("#results"), { space: "results", drawer: null, settingsPage: "general" });
  assert.deepEqual(parseHashRoute("#plugins"), { space: "plugins", drawer: null, settingsPage: "general" });
  assert.deepEqual(parseHashRoute("#general"), { space: "settings", drawer: null, settingsPage: "general" });
  assert.deepEqual(parseHashRoute("#logs"), { space: "settings", drawer: null, settingsPage: "logs" });

  assert.equal(formatHashRoute({ space: "session", drawer: null, settingsPage: "general" }), "#session");
  assert.equal(formatHashRoute({ space: "session", drawer: "stimulation", settingsPage: "general" }), "#stimulation");
  assert.equal(formatHashRoute({ space: "settings", drawer: null, settingsPage: "logs" }), "#logs");
});

test("Session workspace renders Engine group, independent nodes, and live results side panel", () => {
  globalThis.window = {
    location: { hash: "#session" },
    navigator: { language: "en" },
    localStorage: { getItem: () => "en" },
  };
  const html = renderToStaticMarkup(React.createElement(I18nProvider, null, React.createElement(App)));
  assert.match(html, /Experiment pipeline/);
  assert.match(html, /aria-label="Engine controls"/);
  assert.match(html, /id="pipeline-node-acquisition"/);
  assert.match(html, /id="pipeline-node-processing"/);
  assert.match(html, /id="pipeline-node-stimulation"/);
  assert.match(html, /id="pipeline-node-actuation"/);
  assert.match(html, /Live results/);
  assert.match(html, /class="activity-label">Session<\/span>/);
  assert.doesNotMatch(html, /class="workspace-title"/);
  assert.match(html, /class="card trial-panel-empty"/);
  assert.match(html, /Select a stimulation paradigm/);

  globalThis.window = {
    location: { hash: "#acquisition" },
    navigator: { language: "zh" },
    localStorage: { getItem: () => "zh" },
  };
  const zhDrawerHtml = renderToStaticMarkup(React.createElement(I18nProvider, null, React.createElement(App)));
  assert.match(zhDrawerHtml, /实验流程/);
  assert.match(zhDrawerHtml, /class="ui-drawer"/);
  assert.match(zhDrawerHtml, /采集数据源/);
});

test("SignalPreviewCard shares preview polling and retries only unreceived chunks, including final frames", async (t) => {
  const originalPreview = api.acqPreview;
  const originalChunk = api.acqPreviewChunk;
  const calls = [];
  let capture = "cap-1", sequence = 7, fail = false, pendingChunk;
  let scheduled;
  t.mock.method(globalThis, "setTimeout", (fn) => { scheduled = fn; return fn; });
  t.mock.method(globalThis, "clearTimeout", (timer) => { if (timer === scheduled) scheduled = undefined; });
  api.acqPreview = async (gen) => {
    calls.push(`preview:${gen}`);
    const streaming = consoleVal.acquisition.data.streaming;
    return { capture_id: capture, generation: gen, status: streaming ? "capturing" : "finished", enqueued: 2,
      last_enqueued_sequence: streaming ? sequence : 8, chunks: [{ sequence_id: sequence, sample_count: 16 }] };
  };
  api.acqPreviewChunk = async (gen, cap, seq) => {
    calls.push(`chunk:${gen}:${cap}:${seq}`);
    if (fail) throw new Error("chunk not ready");
    if (pendingChunk) await pendingChunk;
    return { generation: gen, capture_id: cap, sequence_id: seq, sample_count: 16, row_indices: [0], values: [[1, 2, 3]] };
  };

  const english = { language: "en", t: (key, params) => translate("en", key, params) };
  const consoleVal = {
    engine: { data: { running: true }, error: null },
    runtime: { status: { generation: "gen-1", applied: { acquisition: "rev-1" } } },
    acquisition: { data: { connected: true, streaming: true, connection_id: "conn-1" } },
    runtimeControls: { operationReason: () => null },
  };
  const sameDeps = (a, b) => !!a && !!b && a.length === b.length && a.every((v, i) => Object.is(v, b[i]));
  const hooks = [];
  let dirty = true;
  let effects = [];
  let tree;

  const settle = async () => {
    for (let round = 0; round < 10; round += 1) {
      if (dirty) {
        let cursor = 0;
        let ctxCall = 0;
        dirty = false;
        const dispatcher = React.__SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED.ReactCurrentDispatcher;
        const previous = dispatcher.current;
        dispatcher.current = {
          useContext: () => (++ctxCall === 1 ? english : consoleVal),
          useRef(initial) { return hooks[cursor++] ??= { current: initial }; },
          useCallback(callback, deps) {
            const i = cursor++;
            if (!sameDeps(hooks[i]?.deps, deps)) hooks[i] = { callback, deps };
            return hooks[i].callback;
          },
          useState(initial) {
            const i = cursor++;
            hooks[i] ??= { value: typeof initial === "function" ? initial() : initial };
            return [hooks[i].value, (next) => {
              const value = typeof next === "function" ? next(hooks[i].value) : next;
              if (!Object.is(value, hooks[i].value)) { hooks[i].value = value; dirty = true; }
            }];
          },
          useEffect(effect, deps) {
            const i = cursor++;
            if (!sameDeps(hooks[i]?.deps, deps)) {
              const prev = hooks[i];
              hooks[i] = { deps };
              effects.push(() => { prev?.cleanup?.(); hooks[i].cleanup = effect(); });
            }
          },
        };
        try { tree = SignalPreviewCard(); }
        finally { dispatcher.current = previous; }
        const queued = effects;
        effects = [];
        queued.forEach((fn) => fn());
      }
      await Promise.resolve();
      await Promise.resolve();
    }
  };

  const tick = async () => {
    const timer = scheduled;
    scheduled = undefined;
    assert.ok(timer, "Expected another card poll");
    await timer(); await settle();
  };

  try {
    await settle();
    assert.deepEqual(calls, [], "Collapsed preview card must not poll the backend");
    assert.equal(tree.props.children, false, "Collapsed preview card must not mount AcquisitionPreview");

    // Expand disclosure -> mounts AcquisitionPreview and fetches once immediately.
    tree.props.onToggle(true);
    await settle();
    assert.ok(tree.props.children, "Expanded preview card mounts preview children");
    assert.deepEqual(calls, ["preview:gen-1", "chunk:gen-1:cap-1:7"]);
    await tick();
    assert.equal(calls.filter((call) => call.startsWith("chunk:")).length, 1);

    consoleVal.acquisition.data.streaming = false;
    dirty = true;
    await settle();
    sequence = 8;
    fail = true;
    await tick();
    fail = false;
    await tick();
    assert.equal(scheduled, undefined);
    assert.equal(calls.filter((call) => call === "chunk:gen-1:cap-1:8").length, 2);
    capture = "cap-2";
    consoleVal.acquisition.data.streaming = true;
    dirty = true;
    await settle();
    assert.ok(calls.includes("chunk:gen-1:cap-2:8"));

    const inspector = () => tree.props.children.props.children[1].props;
    sequence = 9;
    let releaseChunk;
    pendingChunk = new Promise((resolve) => { releaseChunk = resolve; });
    const background = scheduled();
    await settle();
    inspector().onOpenChange(true);
    await settle();
    assert.equal(scheduled, undefined, "The inspector now owns status polling");
    const foreground = inspector().onPreview(await api.acqPreview("gen-1"));
    await settle();
    assert.equal(calls.filter((call) => call === "chunk:gen-1:cap-2:9").length, 1);
    consoleVal.runtime.status.generation = "gen-2";
    dirty = true;
    await settle();
    pendingChunk = undefined;
    const restarted = inspector().onPreview(await api.acqPreview("gen-2"));
    assert.ok(!calls.includes("chunk:gen-2:cap-2:9"), "Only one waveform request should run at a time");
    releaseChunk();
    await Promise.all([background, foreground, restarted]); await settle();
    assert.ok(calls.includes("chunk:gen-2:cap-2:9"));
    assert.equal(tree.props.children.props.children[0].props.chunk.generation, "gen-2");

    // Collapse disclosure -> cleans up polling timer and unmounts preview children.
    tree.props.onToggle(false);
    await settle();
    assert.equal(tree.props.children, false);
    assert.equal(scheduled, undefined);
  } finally {
    hooks.forEach((h) => h?.cleanup?.());
    api.acqPreview = originalPreview;
    api.acqPreviewChunk = originalChunk;
  }
});

test("Actuation node card surfaces recovery notices, failed phase, and non-quarantining fault notices", () => {
  const t = (key, params) => translate("en", key, params);
  const emptyAction = (label, reason = null) => ({ pending: false, error: null, label, reason, run: async () => ({ ok: true, error: null }) });
  const baseModuleInput = (overrides = {}) => ({
    name: "actuation",
    engine: { data: { running: true, acquisition_alive: false, processor_alive: false, stimulation_connected: false, actuation_connected: true }, error: null },
    acquisition: { data: null, error: null, readPending: false, stopReadPending: false },
    stimulation: { data: null, error: null },
    actuation: {
      data: {
        active: false, process_alive: true, connected: true, engine_linked: false, engine_connected: true,
        effector: "omnibci.logger/default@0.1.0",
        last_fault: {
          code: "COMMAND_FAILED", source: "actuation_subsystem", command_id: "cmd-7", target_id: 1,
          message: "motor stalled", quarantined: true, session: "sess-1", received_at: "2026-01-01T00:00:00Z",
        },
        last_state: { armed: false },
      },
      error: null,
    },
    runtimeStatus: {
      running: true, generation: "gen-1", accepted: { actuation: "rev-1" }, applied: { actuation: "rev-1" },
      operations: {}, recovery: { actuation: "Actuation fault (COMMAND_FAILED): motor stalled" }, errors: {},
      stimulation_state: "stopped", stimulation_session: null, actuation_state: "active", actuation_session: "sess-1",
    },
    runtimeError: null,
    runtimeState: { inProgress: false, uncertain: false, recoveryRequired: true },
    accepted: { revision: "rev-1", settings: { "ACTUATION.auto_spawn": true }, bindings: [] },
    bindings: [{ slot: "actuation.effector", selection: { package_id: "omnibci.logger", contribution_id: "default", version: "0.1.0" }, parameters: {} }],
    entries: {},
    settings: { actuation: { "ACTUATION.auto_spawn": true } },
    changed: false,
    readyForModule: true,
    matchesApplied: true,
    matchesAccepted: true,
    currentReason: null,
    moduleValidationError: null,
    operationReason: () => "Recovery required",
    pendingModule: false,
    enginePending: false,
    startPending: false,
    stopPending: false,
    readActionPending: false,
    stopReadActionPending: false,
    t,
    ...overrides,
  });

  const quarantined = deriveModuleState(baseModuleInput());
  assert.equal(quarantined.recoveryReason, "Actuation fault (COMMAND_FAILED): motor stalled");
  assert.equal(quarantined.faultNotice, null);
  assert.equal(quarantined.status, "Recovery required");

  const neutral = { active: false, connected: false, reading: false, readingLabel: "", status: "Not running", progress: null, startPending: false, stopPending: false, hasError: false };
  const overview = derivePipelineOverview({
    configuredByModule: { acquisition: false, processing: false, stimulation: false, actuation: true },
    modules: {
      acquisition: neutral,
      processing: neutral,
      stimulation: neutral,
      actuation: { ...neutral, connected: true, status: quarantined.status, recoveryReason: quarantined.recoveryReason, faultNotice: quarantined.faultNotice },
    },
    t,
  });
  const actStep = overview.steps.find((s) => s.id === "actuation");
  assert.equal(actStep.phase, "failed");

  globalThis.window = { location: { hash: "#session" }, navigator: { language: "en" }, localStorage: { getItem: () => "en" } };
  const html = renderToStaticMarkup(React.createElement(
    I18nProvider,
    null,
    React.createElement(PipelineNodeCard, {
      step: actStep,
      eyebrow: "Optional",
      selected: false,
      state: {
        ...quarantined,
        start: emptyAction(t(quarantined.startLabel), quarantined.startReason),
        stop: emptyAction(t(quarantined.stopLabel), quarantined.stopReason),
        read: emptyAction("Start reading", null),
        stopRead: emptyAction("Stop reading", null),
        restart: { pending: false, run: async () => ({ ok: true, error: null }) },
      },
      bindings: [{ slot: "actuation.effector", selection: { package_id: "omnibci.logger", contribution_id: "default", version: "0.1.0" }, parameters: {} }],
      acquisitionData: null,
      engineRunning: true,
      engineStartReason: null,
      onStartEngine: () => {},
      onOpenModule: () => {},
    }),
  ));
  assert.match(html, /class="node-recovery-banner" role="alert"/);
  assert.match(html, /Actuation fault \(COMMAND_FAILED\): motor stalled/);
  assert.match(html, /Stop actuation/);

  // Non-quarantining fault (INVALID_COMMAND) renders a soft fault notice without failing the card.
  const soft = deriveModuleState(baseModuleInput({
    actuation: {
      data: {
        active: true, process_alive: true, connected: true, engine_linked: true, engine_connected: true,
        effector: "omnibci.logger/default@0.1.0",
        last_fault: {
          code: "INVALID_COMMAND", source: "actuation_subsystem", command_id: "cmd-bad", target_id: 9,
          message: "confidence out of range", quarantined: false, session: "sess-1", received_at: "2026-01-01T00:00:02Z",
        },
        last_state: { armed: true },
      },
      error: null,
    },
    runtimeStatus: {
      running: true, generation: "gen-1", accepted: { actuation: "rev-1" }, applied: { actuation: "rev-1" },
      operations: {}, recovery: {}, errors: {},
      stimulation_state: "stopped", stimulation_session: null, actuation_state: "active", actuation_session: "sess-1",
    },
    runtimeState: { inProgress: false, uncertain: false, recoveryRequired: false },
    operationReason: () => null,
  }));
  assert.equal(soft.recoveryReason, null);
  assert.equal(soft.faultNotice, "INVALID_COMMAND: confidence out of range");
  const softStep = derivePipelineOverview({
    configuredByModule: { acquisition: false, processing: false, stimulation: false, actuation: true },
    modules: {
      acquisition: neutral,
      processing: neutral,
      stimulation: neutral,
      actuation: { ...neutral, active: true, connected: true, status: soft.status, recoveryReason: soft.recoveryReason, faultNotice: soft.faultNotice },
    },
    t,
  }).steps.find((s) => s.id === "actuation");
  assert.equal(softStep.phase, "done");
  const softHtml = renderToStaticMarkup(React.createElement(
    I18nProvider,
    null,
    React.createElement(PipelineNodeCard, {
      step: softStep,
      eyebrow: "Optional",
      selected: false,
      state: {
        ...soft,
        start: emptyAction(t(soft.startLabel), soft.startReason),
        stop: emptyAction(t(soft.stopLabel), soft.stopReason),
        read: emptyAction("Start reading", null),
        stopRead: emptyAction("Stop reading", null),
        restart: { pending: false, run: async () => ({ ok: true, error: null }) },
      },
      bindings: [{ slot: "actuation.effector", selection: { package_id: "omnibci.logger", contribution_id: "default", version: "0.1.0" }, parameters: {} }],
      acquisitionData: null,
      engineRunning: true,
      engineStartReason: null,
      onStartEngine: () => {},
      onOpenModule: () => {},
    }),
  ));
  assert.match(softHtml, /class="node-fault-notice meta" role="status"/);
  assert.match(softHtml, /Last fault: INVALID_COMMAND: confidence out of range/);
});
