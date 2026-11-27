/** Unit tests for one-click Session orchestration: parallel tracks, failure isolation, retry, stop overlap, and conflict gating. */
import assert from "node:assert/strict";
import { after, test } from "node:test";
import React from "react";
import { createServer } from "vite";

const server = await createServer({ server: { middlewareMode: true, hmr: false, ws: false, watch: null } });
after(() => server.close());

const { executeSessionStart, executeSessionStop } = await server.ssrLoadModule("/src/domain/session-runner.ts");
const { derivePreflightReport } = await server.ssrLoadModule("/src/domain/preflight.ts");
const { useSessionRunner } = await server.ssrLoadModule("/src/features/session/useSessionRunner.ts");
const { api } = await server.ssrLoadModule("/src/api/client.ts");
const { translate } = await server.ssrLoadModule("/src/i18n.tsx");
const english = { language: "en", t: (key, params) => translate("en", key, params) };

const labels = {
  engine: "Start engine",
  connect: "Connect",
  read: "Start reading",
  processing: "Start processing",
  stimulation: "Launch stimulation",
  actuation: "Start actuation",
};

function createMockDriver(overrides = {}) {
  const state = {
    engineRunning: false,
    acquisitionConfigured: true,
    sourceConnected: false,
    sourceReading: false,
    processingConfigured: true,
    processingActive: false,
    stimulationConfigured: true,
    stimulationActive: false,
    actuationConfigured: false,
    actuationActive: false,
    ...overrides.initial,
  };
  const log = [];
  const progressLog = [];
  let cancelled = false;

  const driver = {
    state,
    log,
    progressLog,
    cancel: () => { cancelled = true; },
    isCancelled: () => cancelled,
    readSnapshot: () => ({ ...state }),
    labels,
    onProgress: (p) => progressLog.push({ ...p }),
    startEngine: async () => { log.push("engine"); state.engineRunning = true; },
    connectAcquisition: async () => { log.push("connect"); state.sourceConnected = true; },
    startReading: async () => { log.push("read"); state.sourceReading = true; },
    startProcessing: async () => { log.push("processing"); state.processingActive = true; },
    startStimulation: async () => { log.push("stimulation"); state.stimulationActive = true; },
    startActuation: async () => { log.push("actuation"); state.actuationActive = true; },
    stopEngine: async () => {
      log.push("stopEngine");
      state.engineRunning = false;
      state.sourceConnected = false;
      state.sourceReading = false;
      state.processingActive = false;
    },
    stopStimulation: async () => { log.push("stopStimulation"); state.stimulationActive = false; },
    stopActuation: async () => { log.push("stopActuation"); state.actuationActive = false; },
    ...overrides.handlers,
  };
  return driver;
}

test("one-click start runs Engine -> Connect -> Read -> Processing sequentially while launching Stimulation in parallel", async () => {
  const events = [];
  let releaseEngine;
  const engineGate = new Promise((resolve) => { releaseEngine = resolve; });
  const driver = createMockDriver({
    initial: { actuationConfigured: true },
    handlers: {
      startEngine: async () => {
        events.push("engine:start");
        await engineGate;
        events.push("engine:done");
        driver.state.engineRunning = true;
      },
      startStimulation: async () => {
        events.push("stimulation:parallel");
        driver.state.stimulationActive = true;
      },
      startActuation: async () => {
        events.push("actuation:parallel");
        driver.state.actuationActive = true;
      },
    },
  });

  const running = executeSessionStart(driver);
  await Promise.resolve();
  await Promise.resolve();
  assert.ok(events.includes("stimulation:parallel"), "Stimulation launches without waiting for Engine");
  assert.ok(events.includes("actuation:parallel"), "Configured Actuation launches without waiting for Engine");
  assert.equal(driver.state.sourceConnected, false, "Acquisition waits for Engine");

  releaseEngine();
  const result = await running;
  assert.equal(result.ok, true);
  assert.deepEqual(result.failures, []);
  assert.equal(driver.state.sourceConnected, true);
  assert.equal(driver.state.sourceReading, true);
  assert.equal(driver.state.processingActive, true);
  assert.equal(driver.progressLog.at(-1).done, 6);
});

test("engine failure skips acquisition and processing while keeping independent stimulation running, and retry only runs missing steps", async () => {
  let failEngine = true;
  const driver = createMockDriver({
    handlers: {
      startEngine: async () => {
        if (failEngine) throw new Error("Engine worker timeout");
        driver.log.push("engine:retry");
        driver.state.engineRunning = true;
      },
    },
  });

  const first = await executeSessionStart(driver);
  assert.equal(first.ok, false);
  assert.equal(first.failures.length, 1);
  assert.equal(first.failures[0].id, "engine");
  assert.equal(driver.state.stimulationActive, true, "Independent stimulation still starts");
  assert.equal(driver.state.sourceConnected, false);
  assert.equal(driver.state.processingActive, false);
  assert.deepEqual(driver.log, ["stimulation"]);

  failEngine = false;
  const retry = await executeSessionStart(driver);
  assert.equal(retry.ok, true);
  assert.deepEqual(driver.log, ["stimulation", "engine:retry", "connect", "read", "processing"], "Retry does not relaunch stimulation");
});

test("cancellation mid-start prevents subsequent sequential steps, and stopSession stops all active subsystems", async () => {
  const driver = createMockDriver({
    handlers: {
      connectAcquisition: async () => {
        driver.log.push("connect");
        driver.state.sourceConnected = true;
        driver.cancel();
      },
    },
  });

  const outcome = await executeSessionStart(driver);
  assert.equal(outcome.ok, false);
  assert.equal(driver.log.includes("read"), false);
  assert.equal(driver.log.includes("processing"), false);

  const stopFailures = await executeSessionStop(driver);
  assert.deepEqual(stopFailures, []);
  assert.equal(driver.state.engineRunning, false);
  assert.equal(driver.state.stimulationActive, false);
});

function renderRunnerHook(getCtx) {
  const hooks = [];
  const sameDeps = (a, b) => !!a && !!b && a.length === b.length && a.every((v, i) => Object.is(v, b[i]));
  return () => {
    let cursor = 0;
    const dispatcher = React.__SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED.ReactCurrentDispatcher;
    const previous = dispatcher.current;
    dispatcher.current = {
      useContext: () => english,
      useState(initial) {
        const i = cursor++;
        hooks[i] ??= { value: typeof initial === "function" ? initial() : initial };
        return [hooks[i].value, (next) => {
          hooks[i].value = typeof next === "function" ? next(hooks[i].value) : next;
        }];
      },
      useRef(initial) { return hooks[cursor++] ??= { current: initial }; },
      useCallback(cb, deps) {
        const i = cursor++;
        if (!sameDeps(hooks[i]?.deps, deps)) hooks[i] = { value: cb, deps };
        return hooks[i].value;
      },
    };
    try { return useSessionRunner(getCtx()); }
    finally { dispatcher.current = previous; }
  };
}

function makeRunnerContext(overrides = {}) {
  const state = {
    engine: { running: false, acquisition_alive: false, processor_alive: false },
    acquisition: { connected: false, streaming: false, connection_id: null },
    stimulation: { active: false, process_alive: false, connected: false, engine_linked: false },
    actuation: { active: false, process_alive: false, connected: false, engine_linked: false },
    ...overrides.state,
  };
  const modules = {
    acquisition: { activation: { module: "acquisition", revision: "rev-acq", settings: {}, bindings: [] }, ready: true, error: null, conflicted: false },
    processing: { activation: { module: "processing", revision: "rev-proc", settings: {}, bindings: [] }, ready: true, error: null, conflicted: false },
    stimulation: { activation: { module: "stimulation", revision: "rev-stim", settings: {}, bindings: [] }, ready: true, error: null, conflicted: false },
    actuation: { activation: { module: "actuation", revision: "rev-act", settings: {}, bindings: [] }, ready: true, error: null, conflicted: false },
    ...overrides.modules,
  };
  const noop = async () => {};
  const ctx = {
    state,
    connected: true,
    engine: { get data() { return state.engine; }, error: null, refresh: noop },
    acquisition: { get data() { return state.acquisition; }, error: null, refresh: noop },
    runtime: {
      status: { running: false, generation: "gen-1", accepted: {}, applied: {}, operations: {}, recovery: {}, errors: {} },
      refresh: noop,
      execute: async (mod, config, send, onAck) => {
        const op = await send({ operation_id: `op-${mod}`, configuration: config });
        if (op.status === "succeeded") onAck?.(op);
        return op;
      },
    },
    current: {
      entries: overrides.entries ?? {},
      filterOrder: [],
      settings: {},
      modules,
      acknowledge: (mod, _cfg, rev) => { modules[mod].activation = { ...modules[mod].activation, revision: rev }; },
      request: (mod) => ({
        expected_revision: modules[mod].activation?.revision ?? null,
        settings: {},
        bindings: [],
      }),
    },
    runtimeControls: {
      stimulation: { get data() { return state.stimulation; }, error: null, refresh: noop },
      actuation: { get data() { return state.actuation; }, error: null, refresh: noop },
      signal: { data: null, error: null, refresh: noop },
    },
  };
  return ctx;
}

test("useSessionRunner stops Actuation when it finishes starting during Stop session and reports stop failures", async () => {
  for (const failActuationStop of [false, true]) {
    const original = { ...api };
    let releaseActuationStart;
    const actGate = new Promise((resolve) => { releaseActuationStart = resolve; });
    const stopped = [];
    const ctx = makeRunnerContext({
      entries: {
        "stimulation.paradigm": { selection: { package_id: "p", contribution_id: "c", version: "1.0.0" }, parameters: {} },
        "actuation.effector": { selection: { package_id: "e", contribution_id: "c", version: "1.0.0" }, parameters: {} },
      },
    });
    api.engineStatus = async () => ({ ...ctx.state.engine });
    api.stimulationStatus = async () => ({ ...ctx.state.stimulation });
    api.actuationStatus = async () => ({ ...ctx.state.actuation });
    api.moduleStart = async (mod) => {
      if (mod === "stimulation") {
        ctx.state.stimulation = { active: true, process_alive: true, connected: true, engine_linked: false };
        return { status: "succeeded", target_revisions: { stimulation: "rev-stim-2" } };
      }
      await actGate;
      ctx.state.actuation = { active: true, process_alive: true, connected: true, engine_linked: false };
      return { status: "succeeded", target_revisions: { actuation: "rev-act-2" } };
    };
    api.moduleStop = async (mod) => {
      stopped.push(mod);
      if (mod === "actuation" && failActuationStop) throw new Error("Actuation stop failed");
      ctx.state[mod] = { active: false, process_alive: false, connected: false, engine_linked: false };
    };
    api.engineStop = async () => { stopped.push("engine"); ctx.state.engine.running = false; };

    const getRunner = renderRunnerHook(() => ctx);
    try {
      const startPromise = getRunner().startSession();
      await Promise.resolve();
      await Promise.resolve();
      assert.equal(ctx.state.stimulation.active, true, "Stimulation is already running");
      assert.equal(ctx.state.actuation.active, false, "Actuation start is still in-flight");

      const stopPromise = getRunner().stopSession();
      await Promise.resolve();
      await Promise.resolve();
      assert.equal(getRunner().phase, "stopping", "Stop stays in progress while Actuation start is still in-flight");
      assert.deepEqual(stopped, ["stimulation"]);

      releaseActuationStart();
      await Promise.all([startPromise, stopPromise]);

      assert.deepEqual(stopped, ["stimulation", "actuation"], "Actuation receives a stop after settling");
      assert.equal(getRunner().phase, "idle");
      if (failActuationStop) {
        assert.equal(getRunner().failures.length, 1);
        assert.equal(getRunner().failures[0].id, "actuation");
        assert.match(getRunner().failures[0].error, /Actuation stop failed/);
      } else {
        assert.equal(ctx.state.actuation.active, false);
        assert.deepEqual(getRunner().failures, []);
      }
    } finally {
      Object.assign(api, original);
    }
  }
});

test("conflicted modules are blocked in Preflight, Start and Retry without sending stale revisions while independent modules stay eligible", async () => {
  const original = { ...api };
  const sent = [];
  const ctx = makeRunnerContext({
    entries: {
      "processing.decoder": { selection: { package_id: "d", contribution_id: "c", version: "1.0.0" }, parameters: {} },
      "processing.epoch_detector": { selection: { package_id: "ed", contribution_id: "c", version: "1.0.0" }, parameters: {} },
      "stimulation.paradigm": { selection: { package_id: "p", contribution_id: "c", version: "1.0.0" }, parameters: {} },
      "acquisition.source": { selection: { package_id: "s", contribution_id: "c", version: "1.0.0" }, parameters: { address: "local-draft" } },
    },
  });
  ctx.current.modules.processing.conflicted = true;
  ctx.current.modules.processing.activation.revision = "stale-rev";
  ctx.state.engine.running = true;
  ctx.state.acquisition = { connected: true, streaming: true, connection_id: "conn-1" };

  const preflight = derivePreflightReport({
    readyByModule: { acquisition: true, processing: true, stimulation: true, actuation: true },
    conflictedByModule: { acquisition: false, processing: true, stimulation: false, actuation: false },
    bindingsByModule: {
      acquisition: [{ slot: "acquisition.source", selection: { package_id: "s", contribution_id: "c", version: "1.0.0" }, parameters: {} }],
      processing: [
        { slot: "processing.decoder", selection: { package_id: "d", contribution_id: "c", version: "1.0.0" }, parameters: {} },
        { slot: "processing.epoch_detector", selection: { package_id: "ed", contribution_id: "c", version: "1.0.0" }, parameters: {} },
      ],
      stimulation: [{ slot: "stimulation.paradigm", selection: { package_id: "p", contribution_id: "c", version: "1.0.0" }, parameters: {} }],
      actuation: [],
    },
    entries: ctx.current.entries,
    settings: {},
    validationError: () => null,
    t: english.t,
  });
  assert.equal(preflight.allReady, false);
  assert.equal(preflight.items.find((i) => i.id === "processing").status, "missing");
  assert.equal(preflight.items.find((i) => i.id === "stimulation").status, "ok");

  api.moduleStart = async (mod, body) => {
    sent.push({ mod, expected_revision: body.configuration.expected_revision });
    if (mod === "stimulation") ctx.state.stimulation = { active: true, process_alive: true, connected: true, engine_linked: true };
    if (mod === "processing") ctx.state.engine.processor_alive = true;
    return { status: "succeeded", target_revisions: { [mod]: `${mod}-applied` } };
  };

  const getRunner = renderRunnerHook(() => ctx);
  try {
    await getRunner().startSession();
    assert.deepEqual(sent, [{ mod: "stimulation", expected_revision: "rev-stim" }], "Conflicted processing sent no stale request");
    assert.equal(getRunner().failures.length, 1);
    assert.equal(getRunner().failures[0].id, "processing");

    // Retry while still conflicted must still send no stale processing request.
    await getRunner().startSession();
    assert.deepEqual(sent, [{ mod: "stimulation", expected_revision: "rev-stim" }]);

    // Explicitly loading accepted configuration clears conflict and adopts latest revision without touching acquisition draft.
    ctx.current.modules.processing.conflicted = false;
    ctx.current.modules.processing.activation.revision = "latest-rev";
    await getRunner().startSession();
    assert.deepEqual(sent, [
      { mod: "stimulation", expected_revision: "rev-stim" },
      { mod: "processing", expected_revision: "latest-rev" },
    ]);
    assert.deepEqual(getRunner().failures, []);
    assert.equal(ctx.current.entries["acquisition.source"].parameters.address, "local-draft");
  } finally {
    Object.assign(api, original);
  }
});
