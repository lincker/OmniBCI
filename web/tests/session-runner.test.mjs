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
const { useRuntimeControls } = await server.ssrLoadModule("/src/hooks/useRuntimeControls.ts");
const { TopBar } = await server.ssrLoadModule("/src/app/TopBar.tsx");
import { projectedRuntimeFixture } from "./module-fixtures.mjs";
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
    startReading: async (requireProcessing) => { log.push(requireProcessing ? "read:joint" : "read"); state.sourceReading = true; },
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

test("one-click start waits for Processing after Engine and before connecting, with outputs in parallel", async () => {
  const events = [];
  let releaseEngine;
  const engineGate = new Promise((resolve) => { releaseEngine = resolve; });
  const processingStarted = Promise.withResolvers();
  const processingGate = Promise.withResolvers();
  const driver = createMockDriver({
    initial: { actuationConfigured: true },
    handlers: {
      startEngine: async () => {
        events.push("engine:start");
        await engineGate;
        events.push("engine:done");
        driver.state.engineRunning = true;
      },
      startProcessing: async () => {
        events.push("processing:start");
        processingStarted.resolve();
        await processingGate.promise;
        driver.state.processingActive = true;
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
  await processingStarted.promise;
  assert.ok(events.indexOf("engine:done") < events.indexOf("processing:start"));
  assert.equal(driver.state.sourceConnected, false, "Acquisition waits for Processing");
  assert.equal(driver.state.sourceReading, false, "No samples are consumed while Processing starts");
  processingGate.resolve();
  const result = await running;
  assert.equal(result.ok, true);
  assert.deepEqual(result.failures, []);
  assert.equal(driver.state.sourceConnected, true);
  assert.equal(driver.state.sourceReading, true);
  assert.equal(driver.state.processingActive, true);
  assert.deepEqual(driver.log, ["connect", "read:joint"]);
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
  assert.deepEqual(first.skipped.map((s) => s.id), ["processing", "connect", "read"], "Skipped dependent steps are reported when Engine fails");
  assert.equal(driver.state.stimulationActive, true, "Independent stimulation still starts");
  assert.equal(driver.state.sourceConnected, false);
  assert.equal(driver.state.processingActive, false);
  assert.deepEqual(driver.log, ["stimulation"]);

  failEngine = false;
  const retry = await executeSessionStart(driver);
  assert.equal(retry.ok, true);
  assert.deepEqual(driver.log, ["stimulation", "engine:retry", "processing", "connect", "read:joint"], "Retry does not relaunch stimulation");
});

test("a failed or blocked decoder leaves the source unread until retry succeeds", async () => {
  for (const blocked of [false, true]) {
    const driver = createMockDriver({ initial: { blocked: blocked ? { processing: "conflict" } : {} } });
    const startProcessing = driver.startProcessing;
    driver.startProcessing = async () => { throw new Error("startup failed"); };
    const first = await executeSessionStart(driver);
    assert.equal(first.ok, false);
    assert.equal(first.failures[0].error, blocked ? "conflict" : "startup failed");
    assert.deepEqual(first.skipped.map((s) => s.id), ["read"]);
    assert.equal(driver.state.sourceReading, false);
    assert.equal(driver.state.stimulationActive, true);

    driver.state.blocked = {};
    driver.startProcessing = startProcessing;
    const retry = await executeSessionStart(driver);
    assert.equal(retry.ok, true);
    assert.deepEqual(driver.log, ["engine", "stimulation", "connect", "processing", "read:joint"]);
  }
});

test("acquisition-only sessions still read and attaching Processing never restarts a running stream", async () => {
  const driver = createMockDriver({ initial: { processingConfigured: false, stimulationConfigured: false } });
  assert.equal((await executeSessionStart(driver)).ok, true);
  assert.deepEqual(driver.log, ["engine", "connect", "read"]);
  driver.state.processingConfigured = true;
  assert.equal((await executeSessionStart(driver)).ok, true);
  assert.deepEqual(driver.log, ["engine", "connect", "read", "processing"]);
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
  assert.equal(driver.log.includes("read:joint"), false);
  assert.equal(driver.state.processingActive, true);

  const stopFailures = await executeSessionStop(driver);
  assert.deepEqual(stopFailures, []);
  assert.equal(driver.state.engineRunning, false);
  assert.equal(driver.state.processingActive, false);
  assert.equal(driver.state.stimulationActive, false);
});

test("cancelling during startEngine with blocked processing records zero failures, and connect failure marks read as skipped", async () => {
  const cancelledDriver = createMockDriver({
    initial: { blocked: { processing: "Processing conflict" }, stimulationConfigured: false },
    handlers: {
      startEngine: async () => {
        cancelledDriver.state.engineRunning = true;
        cancelledDriver.cancel();
      },
    },
  });
  const cancelledOutcome = await executeSessionStart(cancelledDriver);
  assert.equal(cancelledOutcome.ok, false);
  assert.deepEqual(cancelledOutcome.failures, []);

  const connectFailDriver = createMockDriver({
    initial: { processingConfigured: false, stimulationConfigured: false },
    handlers: {
      connectAcquisition: async () => { throw new Error("Device unreachable"); },
    },
  });
  const connectFailOutcome = await executeSessionStart(connectFailDriver);
  assert.equal(connectFailOutcome.ok, false);
  assert.deepEqual(connectFailOutcome.failures.map((item) => item.id), ["connect"]);
  assert.deepEqual(connectFailOutcome.skipped.map((item) => item.id), ["read"]);
  assert.equal(connectFailDriver.log.includes("read"), false);
  assert.equal(connectFailDriver.log.includes("read:joint"), false);
});

function renderRunnerHook(getCtx, locale = english) {
  const hooks = [];
  const sameDeps = (a, b) => !!a && !!b && a.length === b.length && a.every((v, i) => Object.is(v, b[i]));
  return () => {
    let cursor = 0;
    const dispatcher = React.__SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED.ReactCurrentDispatcher;
    const previous = dispatcher.current;
    dispatcher.current = {
      useContext: () => locale,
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
      useEffect() {},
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
    signal: null,
    ...overrides.state,
  };
  const modules = {
    acquisition: { activation: { module: "acquisition", revision: "rev-acq", settings: {}, bindings: [] }, ready: true, error: null, conflicted: false },
    processing: { activation: { module: "processing", revision: "rev-proc", settings: {}, bindings: [] }, ready: true, error: null, conflicted: false },
    stimulation: { activation: { module: "stimulation", revision: "rev-stim", settings: {}, bindings: [] }, ready: true, error: null, conflicted: false },
    actuation: { activation: { module: "actuation", revision: "rev-act", settings: {}, bindings: [] }, ready: true, error: null, conflicted: false },
    ...overrides.modules,
  };
  const rtStatus = {
    running: false,
    generation: "gen-1",
    accepted: {},
    applied: {},
    operations: {},
    recovery: {},
    errors: {},
    ...overrides.runtimeStatus,
  };
  const fixture = projectedRuntimeFixture({
    engine: state.engine,
    acquisition: state.acquisition,
    stimulation: state.stimulation,
    actuation: state.actuation,
    runtime: rtStatus,
    signal: state.signal,
    onRefresh: overrides.onRefresh ?? (async () => ({
      engine: { ...state.engine },
      runtime: { ...ctx.runtime.status },
      acquisition: { ...state.acquisition },
      stimulation: { ...state.stimulation },
      actuation: { ...state.actuation },
      signal: state.signal,
    })),
  });
  const wrap = (fn, getRefreshed) => ({
    pending: false,
    error: null,
    run: async (...args) => {
      try {
        const value = await fn(...args);
        return { ok: true, error: null, value, refreshed: getRefreshed?.() };
      } catch (cause) {
        return { ok: false, error: cause instanceof Error ? cause.message : String(cause), refreshed: getRefreshed?.() };
      }
    },
  });
  const ctx = {
    state,
    fixture,
    connected: true,
    engine: { get data() { return state.engine; }, error: null, refresh: async () => (await fixture.refreshSnapshot())?.engine ?? null },
    acquisition: { get data() { return state.acquisition; }, error: null, refresh: async () => (await fixture.refreshSnapshot())?.acquisition ?? null },
    runtime: {
      status: rtStatus,
      refresh: async () => (await fixture.refreshSnapshot())?.runtime ?? null,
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
    feed: fixture.view().feed,
    runtimeControls: null,
  };
  const refreshedAll = () => ({
    engine: { ...state.engine },
    runtime: { ...ctx.runtime.status },
    acquisition: { ...state.acquisition },
    stimulation: { ...state.stimulation },
    actuation: { ...state.actuation },
    signal: state.signal,
  });
  const runStartModule = async (mod) => {
    const config = ctx.current.request(mod);
    const op = await ctx.runtime.execute(mod, config, (body) => api.moduleStart(mod, body), (res) => ctx.current.acknowledge(mod, config, res.target_revisions[mod]));
    if (op.status !== "succeeded") throw new Error(op.error ?? `${mod} failed`);
    return op;
  };
  ctx.runtimeControls = {
    stimulation: { get data() { return state.stimulation; }, error: null, refresh: async () => (await fixture.refreshSnapshot())?.stimulation ?? null },
    actuation: { get data() { return state.actuation; }, error: null, refresh: async () => (await fixture.refreshSnapshot())?.actuation ?? null },
    signal: { get data() { return state.signal; }, error: null, refresh: async () => (await fixture.refreshSnapshot())?.signal ?? null },
    start: wrap(async () => api.engineStart(), refreshedAll),
    stop: wrap(async () => api.engineStop(), refreshedAll),
    connectCurrent: wrap(async () => {
      const config = ctx.current.request("acquisition");
      const op = await ctx.runtime.execute("acquisition", config, api.acqConnect, (res) => ctx.current.acknowledge("acquisition", config, res.target_revisions.acquisition));
      if (op.status !== "succeeded") throw new Error(op.error ?? "connect failed");
      return { revision: op.target_revisions.acquisition, status: { ...state.acquisition } };
    }, () => ({ acquisition: { ...state.acquisition }, runtime: { ...ctx.runtime.status } })),
    readCurrent: wrap(async (override) => {
      await api.acqStreamStart(override);
      return { ...state.acquisition };
    }, () => ({ acquisition: { ...state.acquisition } })),
    startProcessing: wrap(() => runStartModule("processing"), refreshedAll),
    launch: wrap(() => runStartModule("stimulation"), () => ({ stimulation: { ...state.stimulation }, runtime: { ...ctx.runtime.status } })),
    stopStim: wrap(async () => api.moduleStop("stimulation"), () => ({ stimulation: { ...state.stimulation }, runtime: { ...ctx.runtime.status } })),
    startActuation: wrap(() => runStartModule("actuation"), () => ({ actuation: { ...state.actuation }, runtime: { ...ctx.runtime.status } })),
    stopActuation: wrap(async () => api.moduleStop("actuation"), () => ({ actuation: { ...state.actuation }, runtime: { ...ctx.runtime.status } })),
  };
  return ctx;
}

function jointEntries() {
  const entry = (id) => ({ selection: { package_id: id, contribution_id: "c", version: "1.0.0" }, parameters: {} });
  return {
    "acquisition.source": entry("s"),
    "processing.decoder": entry("d"),
    "processing.epoch_detector": entry("ed"),
  };
}

test("joint start only reads with a fresh input receipt for this source and decoder, including on retry", async () => {
  const original = { ...api };
  const ctx = makeRunnerContext({ entries: jointEntries() });
  const receipt = {
    generation: "gen-1", connection_id: "conn-1",
    acquisition_revision: "new-source", processing_revision: "new-decoder",
  };
  const ready = { readiness: { ready: true, receipt }, source_error: null };
  let signal;
  const calls = [];
  ctx.state.signal = ready;
  const baseRefresh = ctx.feed.refreshRuntimeSnapshot;
  ctx.feed.refreshRuntimeSnapshot = async () => {
    const snap = await baseRefresh();
    return signal === undefined ? snap : { ...snap, signal };
  };
  api.engineStart = async () => { calls.push("engine"); ctx.state.engine.running = true; };
  api.moduleStart = async (mod) => {
    calls.push(mod);
    ctx.state.engine.processor_alive = true;
    ctx.runtime.status.applied.processing = "new-decoder";
    return { status: "succeeded", target_revisions: { processing: "new-decoder" } };
  };
  api.acqConnect = async () => {
    calls.push("connect");
    ctx.state.acquisition = { connected: true, streaming: false, connection_id: "conn-1" };
    ctx.runtime.status.applied.acquisition = "new-source";
    return { status: "succeeded", target_revisions: { acquisition: "new-source" } };
  };
  api.acqStreamStart = async (request) => {
    calls.push(request);
    ctx.state.acquisition.streaming = true;
  };
  const getRunner = renderRunnerHook(() => ctx);
  try {
    for (signal of [
      { readiness: { ready: false, receipt: null }, source_error: "Source row 100 is missing" },
      { readiness: { ready: true, receipt }, source_error: "Source fault" },
      null,
      { readiness: { ready: false, receipt } },
      { readiness: { ready: true, receipt: null } },
      ...Object.keys(receipt).map((key) => ({ readiness: { ready: true, receipt: { ...receipt, [key]: "old" } } })),
    ]) {
      assert.equal((await getRunner().startSession()).ok, false);
      assert.equal(getRunner().notice, null);
      assert.equal(getRunner().failures[0].id, "read");
      if (signal?.source_error) assert.ok(getRunner().failures[0].error.includes(signal.source_error));
      assert.deepEqual(calls, ["engine", "processing", "connect"]);
    }
    signal = ready;
    assert.equal((await getRunner().startSession()).ok, true);
    assert.deepEqual(calls, ["engine", "processing", "connect",
      { expected_revision: "new-source", generation: "gen-1", connection_id: "conn-1" }]);
    assert.deepEqual(getRunner().failures, []);
  } finally {
    Object.assign(api, original);
  }
});

test("startSession with Processing already active recovers runtime fields from one coherent snapshot and preserves targeted revisions", async () => {
  const original = { ...api };
  const streamRequests = [];
  const serverSnapshot = {
    engine: { running: true, acquisition_alive: true, processor_alive: true },
    acquisition: { connected: true, streaming: false, connection_id: "conn-live" },
    stimulation: { active: false, process_alive: false, connected: false, engine_linked: false },
    actuation: { active: false, process_alive: false, connected: false, engine_linked: false },
    runtime: {
      running: true,
      generation: "gen-live",
      accepted: { acquisition: "rev-acq-target", processing: "rev-proc-live" },
      applied: { acquisition: "rev-acq-live", processing: "rev-proc-live" },
      operations: {},
      recovery: {},
      errors: {},
    },
    signal: {
      readiness: {
        ready: true,
        receipt: {
          generation: "gen-live",
          connection_id: "conn-live",
          acquisition_revision: "rev-acq-live",
          processing_revision: "rev-proc-live",
        },
      },
      source_error: null,
    },
  };
  let startProcessingCalls = 0;
  api.moduleStart = async (mod) => {
    if (mod === "processing") startProcessingCalls += 1;
    return { status: "succeeded", target_revisions: { [mod]: "unexpected" } };
  };
  api.acqConnect = async () => {
    serverSnapshot.acquisition = { connected: true, streaming: false, connection_id: "conn-live" };
    return { status: "succeeded", target_revisions: { acquisition: "rev-acq-target" } };
  };
  api.acqStreamStart = async (request) => {
    streamRequests.push(request);
    serverSnapshot.acquisition.streaming = true;
  };

  // Case 1: Processing already active & already connected, local runtime fields missing (generation/applied/connection_id = null).
  const ctx1 = makeRunnerContext({
    entries: jointEntries(),
    state: {
      engine: { running: true, acquisition_alive: true, processor_alive: true },
      acquisition: { connected: true, streaming: false, connection_id: null },
    },
    runtimeStatus: { running: true, generation: null, applied: null },
    onRefresh: async () => structuredClone(serverSnapshot),
  });
  const getRunner1 = renderRunnerHook(() => ctx1);
  try {
    const res1 = await getRunner1().startSession();
    assert.equal(res1.ok, true);
    assert.equal(startProcessingCalls, 0, "Already-active Processing must not be restarted");
    assert.deepEqual(streamRequests, [{
      expected_revision: "rev-acq-live",
      generation: "gen-live",
      connection_id: "conn-live",
    }]);
    // 1 snapshot GET in startReading + 1 snapshot GET in final refreshAll = 2 total (never 6 per refreshAll).
    assert.equal(ctx1.fixture.refreshCount, 2);

    // Case 2: connectAcquisition targets "rev-acq-target", but snapshot receipt still reports older "rev-acq-live".
    // Targeted revision must be preserved so the conflicting receipt prevents reading.
    streamRequests.length = 0;
    serverSnapshot.acquisition = { connected: false, streaming: false, connection_id: null };
    const ctx2 = makeRunnerContext({
      entries: jointEntries(),
      state: {
        engine: { running: true, acquisition_alive: true, processor_alive: true },
        acquisition: { connected: false, streaming: false, connection_id: null },
      },
      runtimeStatus: { running: true, generation: null, applied: null },
      onRefresh: async () => structuredClone(serverSnapshot),
    });
    const getRunner2 = renderRunnerHook(() => ctx2);
    const res2 = await getRunner2().startSession();
    assert.equal(res2.ok, false);
    assert.equal(getRunner2().failures[0].id, "read");
    assert.deepEqual(streamRequests, [], "Conflicting receipt must prevent reading when targeted revision differs");

    // Case 3: Matching receipt for targeted revision allows reading without restarting Processing.
    serverSnapshot.runtime.applied.acquisition = "rev-acq-target";
    serverSnapshot.signal.readiness.receipt.acquisition_revision = "rev-acq-target";
    const ctx3 = makeRunnerContext({
      entries: jointEntries(),
      state: {
        engine: { running: true, acquisition_alive: true, processor_alive: true },
        acquisition: { connected: false, streaming: false, connection_id: null },
      },
      runtimeStatus: { running: true, generation: null, applied: null },
      onRefresh: async () => structuredClone(serverSnapshot),
    });
    const getRunner3 = renderRunnerHook(() => ctx3);
    const res3 = await getRunner3().startSession();
    assert.equal(res3.ok, true);
    assert.equal(startProcessingCalls, 0);
    assert.deepEqual(streamRequests, [{
      expected_revision: "rev-acq-target",
      generation: "gen-live",
      connection_id: "conn-live",
    }]);

    // Case 4: Processing target P2 with receipt P2 but snapshot applied P1 must still prevent reading.
    streamRequests.length = 0;
    const conflictProcSnapshot = structuredClone(serverSnapshot);
    conflictProcSnapshot.runtime.applied = { acquisition: "rev-acq-target", processing: "P1" };
    conflictProcSnapshot.signal.readiness.receipt = {
      generation: "gen-live",
      connection_id: "conn-live",
      acquisition_revision: "rev-acq-target",
      processing_revision: "P2",
    };
    api.moduleStart = async (mod) => {
      if (mod === "processing") {
        ctx4.state.engine.processor_alive = true;
        return { status: "succeeded", target_revisions: { processing: "P2" } };
      }
      return { status: "succeeded", target_revisions: { [mod]: "unexpected" } };
    };
    const ctx4 = makeRunnerContext({
      entries: jointEntries(),
      state: {
        engine: { running: true, acquisition_alive: true, processor_alive: false },
        acquisition: { connected: true, streaming: false, connection_id: "conn-live" },
      },
      runtimeStatus: { running: true, generation: "gen-live", applied: { acquisition: "rev-acq-target", processing: "P1" } },
      onRefresh: async () => structuredClone(conflictProcSnapshot),
    });
    const getRunner4 = renderRunnerHook(() => ctx4);
    const res4 = await getRunner4().startSession();
    assert.equal(res4.ok, false);
    assert.equal(getRunner4().failures[0].id, "read");
    assert.deepEqual(streamRequests, [], "Conflicting snapshot applied processing revision must prevent reading");

    // Case 5: Joint startup with refreshed applied.acquisition missing must not borrow stale local activation revision.
    const missingAppliedAcq = structuredClone(serverSnapshot);
    missingAppliedAcq.runtime.applied = { processing: "rev-proc-live" };
    missingAppliedAcq.signal.readiness.receipt.acquisition_revision = "rev-acq";
    const ctx5 = makeRunnerContext({
      entries: jointEntries(),
      state: {
        engine: { running: true, acquisition_alive: true, processor_alive: true },
        acquisition: { connected: true, streaming: false, connection_id: "conn-live" },
      },
      runtimeStatus: { running: true, generation: null, applied: null },
      onRefresh: async () => structuredClone(missingAppliedAcq),
    });
    const getRunner5 = renderRunnerHook(() => ctx5);
    const res5 = await getRunner5().startSession();
    assert.equal(res5.ok, false);
    assert.equal(getRunner5().failures[0].id, "read");
    assert.deepEqual(streamRequests, [], "Joint startup must not borrow stale local activation revision when refreshed applied acquisition is missing");

    // Case 6: Fresh joint snapshot with omitted runtime slice must not reuse stale cached generation/revisions.
    const omittedRuntimeSnap = structuredClone(serverSnapshot);
    delete omittedRuntimeSnap.runtime;
    const ctx6 = makeRunnerContext({
      entries: jointEntries(),
      state: {
        engine: { running: true, acquisition_alive: true, processor_alive: true },
        acquisition: { connected: true, streaming: false, connection_id: "conn-live" },
      },
      runtimeStatus: { running: true, generation: "gen-live", applied: { acquisition: "rev-acq-target", processing: "rev-proc-live" } },
    });
    ctx6.feed.refreshRuntimeSnapshot = async () => structuredClone(omittedRuntimeSnap);
    const getRunner6 = renderRunnerHook(() => ctx6);
    const res6 = await getRunner6().startSession();
    assert.equal(res6.ok, false);
    assert.equal(getRunner6().failures[0].id, "read");
    assert.deepEqual(streamRequests, [], "Omitted runtime slice in fresh snapshot must not reuse stale cached identity");
  } finally {
    Object.assign(api, original);
  }
});

test("parallel Stimulation and Actuation startups do not invalidate an already-active Processing readiness GET", async () => {
  const { useResultsFeed } = await server.ssrLoadModule("/src/hooks/useResultsFeed.ts");
  const { useRuntimeConfiguration } = await server.ssrLoadModule("/src/hooks/useRuntimeConfiguration.ts");
  const originalApi = { ...api };
  const originalWebSocket = globalThis.WebSocket;
  class FakeWebSocket { close() {} }
  globalThis.WebSocket = FakeWebSocket;
  for (const mode of ["stimulation", "actuation", "both"]) {
    const streamRequests = [];
    const startedOutputs = [];
    let snapRev = 1;
    const state = {
      stimActive: false,
      actActive: false,
      streaming: false,
    };
    const makeSnap = () => ({
      instance_id: "inst-parallel",
      revision: ++snapRev,
      engine: { running: true, acquisition_alive: true, processor_alive: true, stimulation_connected: false, actuation_connected: false },
      acquisition: { connected: true, streaming: state.streaming, connection_id: "conn-live" },
      stimulation: { active: state.stimActive, process_alive: state.stimActive, connected: state.stimActive, engine_linked: state.stimActive, engine_connected: state.stimActive, paradigm: null },
      actuation: { active: state.actActive, process_alive: state.actActive, connected: state.actActive, engine_linked: state.actActive, engine_connected: state.actActive, effector: null, last_fault: null, last_state: null },
      runtime: {
        running: true,
        generation: "gen-live",
        accepted: { acquisition: "rev-acq", processing: "rev-proc", stimulation: "rev-stim", actuation: "rev-act" },
        applied: { acquisition: "rev-acq", processing: "rev-proc", stimulation: state.stimActive ? "rev-stim" : null, actuation: state.actActive ? "rev-act" : null },
        operations: {},
        recovery: {},
        errors: {},
      },
      signal: {
        readiness: {
          ready: true,
          receipt: {
            generation: "gen-live",
            connection_id: "conn-live",
            acquisition_revision: "rev-acq",
            processing_revision: "rev-proc",
          },
        },
        source_error: null,
      },
    });
    api.results = async () => ({ generation: "gen-live", trials: [] });
    api.runtimeSnapshot = async () => makeSnap();
    api.acqStreamStart = async (req) => {
      streamRequests.push(req);
      state.streaming = true;
    };
    api.moduleStart = async (mod, body) => {
      startedOutputs.push(mod);
      if (mod === "stimulation") state.stimActive = true;
      if (mod === "actuation") state.actActive = true;
      return {
        operation_id: body.operation_id,
        module: mod,
        affected_modules: [mod],
        status: "succeeded",
        target_revisions: { [mod]: mod === "stimulation" ? "rev-stim" : "rev-act" },
        result: { configuration_applied: true, action: "started" },
      };
    };
    const modules = {
      acquisition: { activation: { module: "acquisition", revision: "rev-acq", settings: {}, bindings: [] }, ready: true, error: null, conflicted: false },
      processing: { activation: { module: "processing", revision: "rev-proc", settings: {}, bindings: [] }, ready: true, error: null, conflicted: false },
      stimulation: { activation: { module: "stimulation", revision: "rev-stim", settings: {}, bindings: [] }, ready: true, error: null, conflicted: false },
      actuation: { activation: { module: "actuation", revision: "rev-act", settings: {}, bindings: [] }, ready: true, error: null, conflicted: false },
    };
    const entries = {
      ...jointEntries(),
      ...(mode === "stimulation" || mode === "both" ? { "stimulation.paradigm": { selection: { package_id: "p", contribution_id: "c", version: "1.0.0" }, parameters: {} } } : {}),
      ...(mode === "actuation" || mode === "both" ? { "actuation.effector": { selection: { package_id: "e", contribution_id: "c", version: "1.0.0" }, parameters: {} } } : {}),
    };
    const current = {
      entries,
      filterOrder: [],
      settings: {},
      modules,
      acknowledge: (mod, _cfg, rev) => { modules[mod].activation = { ...modules[mod].activation, revision: rev }; },
      request: (mod) => ({ expected_revision: modules[mod].activation?.revision ?? null, settings: {}, bindings: [] }),
      hasChanges: () => false,
      validationError: () => null,
    };
    const hooks = [];
    const cleanups = [];
    const sameDeps = (a, b) => !!a && !!b && a.length === b.length && a.every((v, i) => Object.is(v, b[i]));
    const renderStack = () => {
      let cursor = 0;
      const pendingEffects = [];
      const dispatcher = React.__SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED.ReactCurrentDispatcher;
      const previous = dispatcher.current;
      dispatcher.current = {
        useContext: () => english,
        useState(initial) {
          const i = cursor++;
          hooks[i] ??= { value: typeof initial === "function" ? initial() : initial };
          return [hooks[i].value, (next) => { hooks[i].value = typeof next === "function" ? next(hooks[i].value) : next; }];
        },
        useRef(initial) { return hooks[cursor++] ??= { current: initial }; },
        useCallback(cb, deps) {
          const i = cursor++;
          if (!sameDeps(hooks[i]?.deps, deps)) hooks[i] = { value: cb, deps };
          return hooks[i].value;
        },
        useEffect(fn, deps) {
          const i = cursor++;
          if (!deps || !sameDeps(hooks[i]?.deps, deps)) {
            hooks[i] = { deps };
            pendingEffects.push(() => {
              cleanups[i]?.();
              cleanups[i] = fn();
            });
          }
        },
      };
      let out;
      try {
        const feed = useResultsFeed(true);
        const snap = feed.runtimeSnapshot;
        const rev = snap?.revision ?? 0;
        const err = feed.runtimeError;
        const engine = { data: snap?.engine ?? null, error: err, refresh: async () => (await feed.refreshRuntimeSnapshot())?.engine ?? null, seed: () => {} };
        const runtime = useRuntimeConfiguration({
          status: snap?.runtime ?? null,
          error: err ? err.message : null,
          refresh: async () => (await feed.refreshRuntimeSnapshot())?.runtime ?? null,
          observationSeq: feed.runtimeObservationSeq,
          markWriteStart: feed.markRuntimeWriteStart,
        });
        const acq = {
          data: snap?.acquisition ?? null,
          error: err,
          pending: false,
          refresh: async () => (await feed.refreshRuntimeSnapshot())?.acquisition ?? null,
          connect: { pending: false, error: null, run: async () => ({ ok: true, error: null }) },
          disconnect: { pending: false, error: null, run: async () => ({ ok: true, error: null }) },
          read: { pending: false, error: null, run: async (req) => { await api.acqStreamStart(req); return { ok: true, error: null, status: { connected: true, streaming: true, connection_id: "conn-live" } }; } },
          stopRead: { pending: false, error: null, run: async () => ({ ok: true, error: null }) },
        };
        const runtimeControls = useRuntimeControls(runtime, current, acq, engine, {
          actuationFault: null,
          actuationState: null,
          refreshSnapshot: feed.refreshRuntimeSnapshot,
          projected: {
            stimulation: { data: snap?.stimulation ?? null, error: err, revision: rev, refresh: async () => (await feed.refreshRuntimeSnapshot())?.stimulation ?? null },
            actuation: { data: snap?.actuation ?? null, error: err, revision: rev, refresh: async () => (await feed.refreshRuntimeSnapshot())?.actuation ?? null },
            signal: { data: snap?.signal ?? null, error: err, revision: rev, refresh: async () => (await feed.refreshRuntimeSnapshot())?.signal ?? null },
          },
        });
        const runner = useSessionRunner({ connected: true, engine, runtime, current, acquisition: acq, runtimeControls, feed });
        out = { feed, runtime, runner };
      } finally {
        dispatcher.current = previous;
      }
      for (const eff of pendingEffects) eff();
      return out;
    };
    try {
      renderStack();
      for (let i = 0; i < 6; i += 1) await Promise.resolve();
      const outcome = await renderStack().runner.startSession();
      assert.equal(outcome.ok, true, `Parallel startup mode=${mode} must succeed`);
      assert.deepEqual(renderStack().runner.failures, []);
      assert.deepEqual(streamRequests, [{
        expected_revision: "rev-acq",
        generation: "gen-live",
        connection_id: "conn-live",
      }]);
      const expectedOutputs = mode === "both" ? ["stimulation", "actuation"] : [mode];
      assert.deepEqual(startedOutputs, expectedOutputs);
    } finally {
      for (const c of cleanups) c?.();
    }
  }
  Object.assign(api, originalApi);
  globalThis.WebSocket = originalWebSocket;
});

test("session completion reconciles tracked uncertain operations by ID while issuing one snapshot GET", async () => {
  const { useRuntimeConfiguration } = await server.ssrLoadModule("/src/hooks/useRuntimeConfiguration.ts");
  const { runtimeConfigApi } = await server.ssrLoadModule("/src/api/runtime-config.ts");
  const originalApi = { ...api };
  const originalRuntimeApi = { ...runtimeConfigApi };
  const serverAcq = { connected: false, streaming: false, connection_id: null };
  let ownOp = null;
  const lookedUpOps = [];
  const otherOp = {
    operation_id: "other-client-op",
    module: "acquisition",
    affected_modules: ["acquisition"],
    status: "succeeded",
    target_revisions: { acquisition: "other-rev" },
  };
  api.acqConnect = async (body) => {
    ownOp = {
      operation_id: body.operation_id,
      module: "acquisition",
      affected_modules: ["acquisition"],
      status: "succeeded",
      target_revisions: { acquisition: "rev-acq-recovered" },
      result: { configuration_applied: true, action: "connected" },
    };
    serverAcq.connected = true;
    serverAcq.connection_id = "conn-recovered";
    throw new Error("Connection reply lost");
  };
  runtimeConfigApi.operation = async (id) => {
    lookedUpOps.push(id);
    assert.equal(id, ownOp.operation_id);
    return ownOp;
  };
  const fixture = projectedRuntimeFixture({
    engine: { running: true, acquisition_alive: true, processor_alive: false, stimulation_connected: false, actuation_connected: false },
    acquisition: { ...serverAcq },
    runtime: { running: true, generation: "gen-1", accepted: {}, applied: {}, operations: {}, recovery: {}, errors: {} },
    onRefresh: async () => ({
      engine: { running: true, acquisition_alive: true, processor_alive: false, stimulation_connected: false, actuation_connected: false },
      acquisition: { ...serverAcq },
      runtime: { running: true, generation: "gen-1", accepted: {}, applied: {}, operations: { acquisition: otherOp }, recovery: {}, errors: {} },
      signal: null,
    }),
  });
  const modules = {
    acquisition: { activation: { module: "acquisition", revision: "rev-acq", settings: {}, bindings: [] }, ready: true, error: null, conflicted: false },
    processing: { activation: { module: "processing", revision: null, settings: {}, bindings: [] }, ready: true, error: null, conflicted: false },
    stimulation: { activation: { module: "stimulation", revision: null, settings: {}, bindings: [] }, ready: true, error: null, conflicted: false },
    actuation: { activation: { module: "actuation", revision: null, settings: {}, bindings: [] }, ready: true, error: null, conflicted: false },
  };
  const current = {
    entries: { "acquisition.source": { selection: { package_id: "s", contribution_id: "c", version: "1.0.0" }, parameters: {} } },
    filterOrder: [],
    settings: {},
    modules,
    acknowledge: (mod, _cfg, rev) => { modules[mod].activation = { ...modules[mod].activation, revision: rev }; },
    request: (mod) => ({ expected_revision: modules[mod].activation?.revision ?? null, settings: {}, bindings: [] }),
    hasChanges: () => false,
    validationError: () => null,
  };
  const hooks = [];
  const sameDeps = (a, b) => !!a && !!b && a.length === b.length && a.every((v, i) => Object.is(v, b[i]));
  const renderStack = () => {
    let cursor = 0;
    const dispatcher = React.__SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED.ReactCurrentDispatcher;
    const previous = dispatcher.current;
    dispatcher.current = {
      useContext: () => english,
      useState(initial) {
        const i = cursor++;
        hooks[i] ??= { value: typeof initial === "function" ? initial() : initial };
        return [hooks[i].value, (next) => { hooks[i].value = typeof next === "function" ? next(hooks[i].value) : next; }];
      },
      useRef(initial) { return hooks[cursor++] ??= { current: initial }; },
      useCallback(cb, deps) {
        const i = cursor++;
        if (!sameDeps(hooks[i]?.deps, deps)) hooks[i] = { value: cb, deps };
        return hooks[i].value;
      },
      useEffect() {},
    };
    try {
      const projected = fixture.view();
      const runtime = useRuntimeConfiguration(projected.runtime);
      const engine = { data: projected.engine.data, error: null, refresh: projected.engine.refresh, seed: () => {} };
      const acq = {
        data: projected.acquisition.data,
        error: null,
        pending: false,
        refresh: projected.acquisition.refresh,
        connect: {
          pending: false,
          error: null,
          run: async (cfg) => {
            try {
              const op = await runtime.execute("acquisition", cfg, api.acqConnect, (res) => current.acknowledge("acquisition", cfg, res.target_revisions.acquisition));
              return { ok: op.status === "succeeded", error: op.error ?? null, value: op.target_revisions.acquisition, status: { ...serverAcq } };
            } catch (cause) {
              return { ok: false, error: cause instanceof Error ? cause.message : String(cause) };
            }
          },
        },
        disconnect: { pending: false, error: null, run: async () => ({ ok: true, error: null }) },
        read: { pending: false, error: null, run: async () => ({ ok: true, error: null }) },
        stopRead: { pending: false, error: null, run: async () => ({ ok: true, error: null }) },
      };
      const runtimeControls = useRuntimeControls(runtime, current, acq, engine, projected.liveTelemetry);
      const runner = useSessionRunner({
        connected: true,
        engine,
        runtime,
        current,
        acquisition: acq,
        runtimeControls,
        feed: projected.feed,
      });
      return { runtime, runner };
    } finally {
      dispatcher.current = previous;
    }
  };
  try {
    const startOutcome = await renderStack().runner.startSession();
    assert.equal(startOutcome.ok, false);
    assert.deepEqual(lookedUpOps, [ownOp.operation_id], "Session completion must reconcile tracked uncertain operations by ID");
    const after = renderStack();
    assert.equal(after.runtime.state("acquisition").uncertain, false, "Uncertain state must clear after tracked operation reconciliation");
    assert.equal(after.runtime.state("acquisition").blocked, false);
    assert.equal(modules.acquisition.activation.revision, "rev-acq-recovered");
    // 1 snapshot GET in connectCurrent.run() + 1 snapshot GET in final refreshAll() = 2 total.
    assert.equal(fixture.refreshCount, 2);
  } finally {
    Object.assign(api, originalApi);
    Object.assign(runtimeConfigApi, originalRuntimeApi);
  }
});

test("stopping while input confirmation is pending prevents a late stream start and avoids spurious readiness failures", async () => {
  for (const signalOutcome of [
    { readiness: { ready: true, receipt: { generation: "gen-1", connection_id: "conn-1", acquisition_revision: "rev-acq", processing_revision: "rev-proc" } } },
    { readiness: { ready: false, receipt: null } },
  ]) {
    const original = { ...api };
    const checking = Promise.withResolvers();
    const confirmation = Promise.withResolvers();
    let firstRefresh = true;
    const ctx = makeRunnerContext({
      entries: jointEntries(),
      state: {
        engine: { running: true, acquisition_alive: true, processor_alive: true },
        acquisition: { connected: true, streaming: false, connection_id: "conn-1" },
      },
      runtimeStatus: { running: true, applied: { processing: "rev-proc", acquisition: "rev-acq" } },
      onRefresh: async () => {
        if (firstRefresh) {
          firstRefresh = false;
          checking.resolve();
          const signal = await confirmation.promise;
          return {
            engine: { ...ctx.state.engine },
            runtime: { ...ctx.runtime.status },
            acquisition: { ...ctx.state.acquisition },
            stimulation: { ...ctx.state.stimulation },
            actuation: { ...ctx.state.actuation },
            signal,
          };
        }
        return {
          engine: { ...ctx.state.engine },
          runtime: { ...ctx.runtime.status },
          acquisition: { ...ctx.state.acquisition },
          stimulation: { ...ctx.state.stimulation },
          actuation: { ...ctx.state.actuation },
          signal: null,
        };
      },
    });
    const calls = [];
    const translatedKeys = [];
    const trackedLocale = {
      language: "en",
      t: (key, params) => {
        translatedKeys.push(key);
        return translate("en", key, params);
      },
    };
    api.acqStreamStart = async () => { calls.push("read"); };
    api.engineStop = async () => {
      calls.push("stop");
      ctx.state.engine = { running: false, acquisition_alive: false, processor_alive: false };
      ctx.state.acquisition = { connected: false, streaming: false, connection_id: null };
    };
    const getRunner = renderRunnerHook(() => ctx, trackedLocale);
    try {
      const start = getRunner().startSession();
      await checking.promise;
      const stop = getRunner().stopSession();
      confirmation.resolve(signalOutcome);
      await stop;
      const startOutcome = await start;
      assert.equal(startOutcome.ok, false);
      assert.deepEqual(getRunner().failures, []);
      assert.deepEqual(calls, ["stop"]);
      assert.equal(translatedKeys.includes("session.error.inputNotReady"), false,
        "Post-refresh cancellation guard must return before validating readiness");
      assert.equal(translatedKeys.includes("run.reason.notConnected"), false,
        "Post-refresh cancellation guard must return before validating identity");
    } finally {
      Object.assign(api, original);
    }
  }
});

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

test("connected-but-inactive external stimulation is enabled on Start session and stop failures use localized labels", async () => {
  const original = { ...api };
  const started = [];
  const ctx = makeRunnerContext({
    state: {
      stimulation: { active: false, process_alive: false, connected: true, engine_linked: false },
    },
    entries: {
      "stimulation.paradigm": { selection: { package_id: "p", contribution_id: "c", version: "1.0.0" }, parameters: {} },
    },
  });
  api.moduleStart = async (mod) => {
    started.push(mod);
    ctx.state.stimulation = { active: true, process_alive: false, connected: true, engine_linked: false };
    return { status: "succeeded", target_revisions: { stimulation: "rev-stim-2" } };
  };
  api.moduleStop = async () => { throw new Error("停止超时"); };
  api.engineStatus = async () => ({ ...ctx.state.engine });
  api.stimulationStatus = async () => ({ ...ctx.state.stimulation });
  api.actuationStatus = async () => ({ ...ctx.state.actuation });

  const chinese = { language: "zh", t: (key, params) => translate("zh", key, params) };
  const getRunner = renderRunnerHook(() => ctx, chinese);
  try {
    assert.equal(getRunner().anyRunning, false, "Connected-but-inactive external stimulation shows Start session");
    await getRunner().startSession();
    assert.deepEqual(started, ["stimulation"], "Clicking Start session enables connected-but-inactive external stimulation");
    assert.equal(getRunner().anyRunning, true);
    assert.equal(getRunner().notice, "实验已启动", "Successful start flashes localized success notice");

    await getRunner().stopSession();
    assert.equal(getRunner().notice, null, "Stopping session clears start success notice");
    assert.equal(getRunner().failures.length, 1);
    assert.equal(getRunner().failures[0].label, "刺激", "Stop failure uses localized label in Chinese UI");
  } finally {
    Object.assign(api, original);
  }
});

test("useSessionRunner delegates through real useRuntimeControls so card buttons lock during startup, notices survive, and generation comes from single snapshot refresh", async () => {
  const originalApi = { ...api };
  const originalDoc = globalThis.document;
  globalThis.document = { hidden: true };

  let releaseEngine;
  const engineGate = new Promise((resolve) => { releaseEngine = resolve; });
  let streamIdentity = null;
  let serverGeneration = null;
  const serverEngine = { running: false, acquisition_alive: false, processor_alive: false, stimulation_connected: false, actuation_connected: false };
  const serverAcq = { connected: false, streaming: false, connection_id: null };
  const serverStim = { active: false, process_alive: false, connected: false, engine_linked: false, engine_connected: false, paradigm: null };
  const serverAct = { active: false, process_alive: false, connected: false, engine_linked: false, engine_connected: false, effector: null, last_fault: null, last_state: null };

  const legacyFail = (name) => async () => assert.fail(`Legacy endpoint ${name} must not be called`);
  api.engineStatus = legacyFail("engineStatus");
  api.acquisitionStatus = legacyFail("acquisitionStatus");
  api.stimulationStatus = legacyFail("stimulationStatus");
  api.actuationStatus = legacyFail("actuationStatus");
  api.engineStart = async () => {
    await engineGate;
    serverEngine.running = true;
    serverGeneration = "fresh-gen-99";
  };
  api.acqConnect = async () => {
    serverAcq.connected = true;
    serverAcq.connection_id = "fresh-conn-7";
    return { status: "succeeded", target_revisions: { acquisition: "rev-acq-fresh" } };
  };
  api.acqStreamStart = async (req) => {
    streamIdentity = req;
    serverAcq.streaming = true;
  };
  api.moduleStart = async (mod) => {
    if (mod === "stimulation") {
      return { status: "succeeded", target_revisions: { stimulation: "rev-stim-2" }, result: { action: "prepared" } };
    }
    return { status: "succeeded", target_revisions: { [mod]: "rev-2" } };
  };

  // Deliberately freeze rendered React state (engine.data stays running:false, runtime.status.generation stays null)
  // while the projected fixture returns live snapshots to prove runner uses coherent refresh return values.
  const fixture = projectedRuntimeFixture({
    engine: { ...serverEngine },
    acquisition: { ...serverAcq },
    stimulation: { ...serverStim },
    actuation: { ...serverAct },
    runtime: { running: false, generation: null, accepted: {}, applied: null, operations: {}, recovery: {}, errors: {} },
    onRefresh: async () => ({
      engine: { ...serverEngine },
      acquisition: { ...serverAcq },
      stimulation: { ...serverStim },
      actuation: { ...serverAct },
      runtime: { running: serverEngine.running, generation: serverGeneration, accepted: {}, applied: null, operations: {}, recovery: {}, errors: {} },
      signal: null,
    }),
  });
  const staleEngine = { data: { running: false, acquisition_alive: false, processor_alive: false }, error: null, refresh: async () => (await fixture.refreshSnapshot())?.engine ?? null, seed: () => {} };
  const staleRuntime = {
    status: { running: false, generation: null, accepted: {}, applied: null, operations: {}, recovery: {}, errors: {} },
    error: null,
    state: () => ({ inProgress: false, uncertain: false, recoveryRequired: false, blocked: false }),
    refresh: async () => (await fixture.refreshSnapshot())?.runtime ?? null,
    execute: async (mod, config, send, onAck) => {
      const op = await send({ operation_id: `op-${mod}`, configuration: config });
      if (op.status === "succeeded") onAck?.(op);
      return op;
    },
  };
  const modules = {
    acquisition: { activation: { module: "acquisition", revision: "rev-acq", settings: {}, bindings: [] }, ready: true, error: null, conflicted: false },
    processing: { activation: { module: "processing", revision: null, settings: {}, bindings: [] }, ready: true, error: null, conflicted: false },
    stimulation: { activation: { module: "stimulation", revision: "rev-stim", settings: { "STIMULATION.auto_spawn": false }, bindings: [] }, ready: true, error: null, conflicted: false },
    actuation: { activation: { module: "actuation", revision: null, settings: {}, bindings: [] }, ready: true, error: null, conflicted: false },
  };
  const current = {
    entries: {
      "acquisition.source": { selection: { package_id: "s", contribution_id: "c", version: "1.0.0" }, parameters: {} },
      "stimulation.paradigm": { selection: { package_id: "p", contribution_id: "c", version: "1.0.0" }, parameters: {} },
    },
    filterOrder: [],
    settings: { stimulation: { "STIMULATION.auto_spawn": false } },
    modules,
    acknowledge: (mod, _cfg, rev) => { modules[mod].activation = { ...modules[mod].activation, revision: rev }; },
    request: (mod) => ({ expected_revision: modules[mod].activation?.revision ?? null, settings: {}, bindings: [] }),
    hasChanges: () => false,
    validationError: () => null,
  };
  const acq = {
    data: { connected: false, streaming: false, connection_id: null },
    error: null,
    pending: false,
    refresh: async () => (await fixture.refreshSnapshot())?.acquisition ?? null,
    connect: {
      pending: false,
      error: null,
      run: async (cfg) => {
        const op = await staleRuntime.execute("acquisition", cfg, api.acqConnect, (res) => current.acknowledge("acquisition", cfg, res.target_revisions.acquisition));
        return { ok: op.status === "succeeded", error: op.error ?? null, value: op.target_revisions.acquisition, status: { ...serverAcq } };
      },
    },
    disconnect: { pending: false, error: null, run: async () => ({ ok: true, error: null }) },
    read: {
      pending: false,
      error: null,
      run: async (req) => { await api.acqStreamStart(req); return { ok: true, error: null, status: { ...serverAcq } }; },
    },
    stopRead: { pending: false, error: null, run: async () => ({ ok: true, error: null }) },
  };

  const hooks = [];
  const sameDeps = (a, b) => !!a && !!b && a.length === b.length && a.every((v, i) => Object.is(v, b[i]));
  const renderCombined = () => {
    let cursor = 0;
    const dispatcher = React.__SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED.ReactCurrentDispatcher;
    const previous = dispatcher.current;
    dispatcher.current = {
      useContext: () => english,
      useState(initial) {
        const i = cursor++;
        hooks[i] ??= { value: typeof initial === "function" ? initial() : initial };
        return [hooks[i].value, (next) => { hooks[i].value = typeof next === "function" ? next(hooks[i].value) : next; }];
      },
      useRef(initial) { return hooks[cursor++] ??= { current: initial }; },
      useCallback(cb, deps) {
        const i = cursor++;
        if (!sameDeps(hooks[i]?.deps, deps)) hooks[i] = { value: cb, deps };
        return hooks[i].value;
      },
      useEffect() {},
    };
    try {
      const projected = fixture.view();
      const runtimeControls = useRuntimeControls(staleRuntime, current, acq, staleEngine, projected.liveTelemetry);
      const runner = useSessionRunner({
        connected: true,
        engine: staleEngine,
        runtime: staleRuntime,
        current,
        acquisition: acq,
        runtimeControls,
        feed: projected.feed,
      });
      return { runtimeControls, runner };
    } finally {
      dispatcher.current = previous;
    }
  };

  try {
    const initial = renderCombined();
    const startPromise = initial.runner.startSession();
    await Promise.resolve();
    await Promise.resolve();

    // While engine start is in-flight, shared runtimeControls locks card controls.
    const during = renderCombined();
    assert.equal(during.runtimeControls.enginePending, true, "Engine start button must be locked during Session start");
    assert.equal(during.runtimeControls.pending("acquisition"), true, "Acquisition controls must be locked while Engine starts");
    assert.equal(during.runtimeControls.notices.stimulation, "run.externalPrepared", "External stimulation prepared notice must be preserved");

    releaseEngine();
    await startPromise;

    assert.deepEqual(
      streamIdentity,
      { expected_revision: "rev-acq-fresh", generation: "fresh-gen-99", connection_id: "fresh-conn-7" },
      "Start reading receives fresh generation, revision, and connection_id directly from return values even without React re-render",
    );
    assert.deepEqual(renderCombined().runner.failures, []);
    // With mocked acq: 1 snapshot GET per useRuntimeControls action (launch, start, connect, read) + 1 final refreshAll().
    assert.equal(fixture.refreshCount, 5);
  } finally {
    Object.assign(api, originalApi);
    globalThis.document = originalDoc;
  }
});

test("restartModule restores acquisition reading after reconnect and halts immediately when any stop step fails", async () => {
  const originalApi = { ...api };
  const originalDoc = globalThis.document;
  globalThis.document = { hidden: true };

  const events = [];
  let failStopRead = false;
  let failProcStop = false;
  let acqState = { connected: true, streaming: true, connection_id: "conn-1" };
  let streamReq = null;

  api.moduleStop = async (mod) => {
    events.push(`stop:${mod}`);
    if (failProcStop) throw new Error("Processing stop refused");
  };
  api.moduleStart = async (mod) => {
    events.push(`start:${mod}`);
    return { status: "succeeded", target_revisions: { [mod]: "rev-next" } };
  };

  const runtimeStatus = {
    running: true,
    generation: "gen-42",
    accepted: { acquisition: "rev-2", processing: "rev-p1", engine: "eng-1" },
    applied: { acquisition: "rev-2", processing: "rev-p1", engine: "eng-1" },
    operations: {},
    recovery: {},
    errors: {},
  };
  const readySignal = () => ({
    active_input: null,
    readiness: {
      ready: true,
      receipt: {
        generation: "gen-42",
        connection_id: acqState.connection_id,
        acquisition_revision: "rev-2",
        processing_revision: "rev-p1",
      },
    },
    source_error: null,
  });
  const fixture = projectedRuntimeFixture({
    engine: { running: true, acquisition_alive: true, processor_alive: true, stimulation_connected: false, actuation_connected: false },
    acquisition: acqState,
    runtime: runtimeStatus,
    signal: readySignal(),
    onRefresh: async () => ({
      engine: { running: true, acquisition_alive: true, processor_alive: true, stimulation_connected: false, actuation_connected: false },
      acquisition: { ...acqState },
      runtime: runtimeStatus,
      signal: readySignal(),
    }),
  });
  const runtime = {
    status: runtimeStatus,
    error: null,
    state: () => ({ inProgress: false, uncertain: false, recoveryRequired: false, blocked: false }),
    refresh: async () => (await fixture.refreshSnapshot())?.runtime ?? null,
    execute: async (mod, config, send, onAck) => {
      const op = await send({ operation_id: `op-${mod}`, configuration: config });
      if (op.status === "succeeded") onAck?.(op);
      return op;
    },
  };
  const modules = {
    acquisition: { activation: { module: "acquisition", revision: "rev-1", settings: {}, bindings: [] }, ready: true, error: null, conflicted: false },
    processing: { activation: { module: "processing", revision: "rev-p1", settings: {}, bindings: [] }, ready: true, error: null, conflicted: false },
    stimulation: { activation: { module: "stimulation", revision: null, settings: {}, bindings: [] }, ready: true, error: null, conflicted: false },
    actuation: { activation: { module: "actuation", revision: null, settings: {}, bindings: [] }, ready: true, error: null, conflicted: false },
  };
  const current = {
    entries: {},
    filterOrder: [],
    settings: {},
    modules,
    acknowledge: (mod, _cfg, rev) => { modules[mod].activation = { ...modules[mod].activation, revision: rev }; },
    request: (mod) => ({ expected_revision: modules[mod].activation?.revision ?? null, settings: {}, bindings: [] }),
    hasChanges: () => false,
    validationError: () => null,
  };
  const acq = {
    get data() { return acqState; },
    error: null,
    pending: false,
    refresh: async () => (await fixture.refreshSnapshot())?.acquisition ?? null,
    stopRead: {
      pending: false,
      error: null,
      run: async () => {
        events.push("stopRead");
        if (failStopRead) return { ok: false, error: "Stop read failed" };
        acqState = { ...acqState, streaming: false };
        return { ok: true, error: null, status: { ...acqState } };
      },
    },
    disconnect: {
      pending: false,
      error: null,
      run: async () => {
        events.push("disconnect");
        acqState = { connected: false, streaming: false, connection_id: null };
        return { ok: true, error: null, status: { ...acqState } };
      },
    },
    connect: {
      pending: false,
      error: null,
      run: async () => {
        events.push("connect");
        acqState = { connected: true, streaming: false, connection_id: "conn-2" };
        return { ok: true, error: null, value: "rev-2", status: { ...acqState } };
      },
    },
    read: {
      pending: false,
      error: null,
      run: async (req) => {
        events.push("read");
        streamReq = req;
        acqState = { ...acqState, streaming: true };
        return { ok: true, error: null, status: { ...acqState } };
      },
    },
  };
  const engine = { data: { running: true, acquisition_alive: true, processor_alive: true }, error: null, refresh: async () => engine.data, seed: () => {} };

  const hooks = [];
  const sameDeps = (a, b) => !!a && !!b && a.length === b.length && a.every((v, i) => Object.is(v, b[i]));
  const renderControls = () => {
    let cursor = 0;
    const dispatcher = React.__SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED.ReactCurrentDispatcher;
    const previous = dispatcher.current;
    dispatcher.current = {
      useContext: () => english,
      useState(initial) {
        const i = cursor++;
        hooks[i] ??= { value: typeof initial === "function" ? initial() : initial };
        return [hooks[i].value, (next) => { hooks[i].value = typeof next === "function" ? next(hooks[i].value) : next; }];
      },
      useRef(initial) { return hooks[cursor++] ??= { current: initial }; },
      useCallback(cb, deps) {
        const i = cursor++;
        if (!sameDeps(hooks[i]?.deps, deps)) hooks[i] = { value: cb, deps };
        return hooks[i].value;
      },
      useEffect() {},
    };
    try { return useRuntimeControls(runtime, current, acq, engine, fixture.view().liveTelemetry); }
    finally { dispatcher.current = previous; }
  };

  try {
    // 1. Happy path: Acquisition was reading -> stopRead -> disconnect -> connect -> read restored with fresh identity.
    const res1 = await renderControls().restartModule("acquisition");
    assert.equal(res1.ok, true);
    assert.deepEqual(events, ["stopRead", "disconnect", "connect", "read"]);
    assert.deepEqual(streamReq, { expected_revision: "rev-2", generation: "gen-42", connection_id: "conn-2" });

    // 2. Failure path: stopRead fails -> must NOT disconnect or reconnect.
    events.length = 0;
    failStopRead = true;
    const res2 = await renderControls().restartModule("acquisition");
    assert.equal(res2.ok, false);
    assert.deepEqual(events, ["stopRead"]);

    // 3. Failure path: processing stop fails -> must NOT start processing.
    events.length = 0;
    failProcStop = true;
    const res3 = await renderControls().restartModule("processing");
    assert.equal(res3.ok, false);
    assert.deepEqual(events, ["stop:processing"]);
  } finally {
    Object.assign(api, originalApi);
    globalThis.document = originalDoc;
  }
});

test("restartModule(acquisition) enforces D4 signal readiness when Processing was active and keeps manual Start reading permissive", async () => {
  const originalDoc = globalThis.document;
  globalThis.document = { hidden: true };

  const runReconnectCase = async ({
    initialStreaming = true,
    initialProcessorAlive = true,
    postProcessorAlive = initialProcessorAlive,
    postGeneration = "gen-42",
    postApplied = { acquisition: "rev-2", processing: "rev-p1", engine: "eng-1" },
    postSignal = {
      active_input: null,
      readiness: {
        ready: true,
        receipt: {
          generation: "gen-42",
          connection_id: "conn-2",
          acquisition_revision: "rev-2",
          processing_revision: "rev-p1",
        },
      },
      source_error: null,
    },
    connectStatusConnectionId = "conn-2",
    connectRevision = "rev-2",
    refreshSequence = null,
  } = {}) => {
    const events = [];
    const readRequests = [];
    let acqState = { connected: true, streaming: initialStreaming, connection_id: "conn-1" };
    let engineState = { running: true, acquisition_alive: true, processor_alive: initialProcessorAlive, stimulation_connected: false, actuation_connected: false };
    let runtimeStatus = {
      running: true,
      generation: "gen-42",
      accepted: { acquisition: "rev-1", processing: "rev-p1", engine: "eng-1" },
      applied: { acquisition: "rev-1", processing: "rev-p1", engine: "eng-1" },
      operations: {},
      recovery: {},
      errors: {},
    };
    let refreshIdx = 0;
    let connectedOnce = false;
    let connectCount = 0;
    const fixture = projectedRuntimeFixture({
      engine: engineState,
      acquisition: acqState,
      runtime: runtimeStatus,
      signal: postSignal,
      onRefresh: async () => {
        if (connectedOnce && refreshSequence && refreshIdx < refreshSequence.length) {
          const item = refreshSequence[refreshIdx++];
          return typeof item === "function" ? item() : item;
        }
        return {
          engine: { ...engineState },
          acquisition: { ...acqState },
          runtime: { ...runtimeStatus },
          signal: postSignal,
        };
      },
    });
    const runtime = {
      get status() { return runtimeStatus; },
      error: null,
      state: () => ({ inProgress: false, uncertain: false, recoveryRequired: false, blocked: false }),
      refresh: async () => (await fixture.refreshSnapshot())?.runtime ?? null,
      execute: async () => { throw new Error("unexpected execute"); },
    };
    const modules = {
      acquisition: {
        activation: {
          module: "acquisition",
          revision: "rev-1",
          settings: {},
          bindings: [{ slot: "acquisition.source", kind: "acquisition", selection: { package_id: "example.source", version: "1.0.0", contribution_id: "main" }, parameters: {} }],
        },
        ready: true,
        error: null,
        conflicted: false,
      },
      processing: { activation: { module: "processing", revision: "rev-p1", settings: {}, bindings: [] }, ready: true, error: null, conflicted: false },
      stimulation: { activation: { module: "stimulation", revision: null, settings: {}, bindings: [] }, ready: true, error: null, conflicted: false },
      actuation: { activation: { module: "actuation", revision: null, settings: {}, bindings: [] }, ready: true, error: null, conflicted: false },
    };
    const current = {
      entries: {},
      filterOrder: [],
      settings: {},
      modules,
      acknowledge: (mod, _cfg, rev) => { modules[mod].activation = { ...modules[mod].activation, revision: rev }; },
      request: (mod) => ({ expected_revision: modules[mod].activation?.revision ?? null, settings: {}, bindings: [] }),
      hasChanges: () => false,
      validationError: () => null,
    };
    const acq = {
      get data() { return acqState; },
      error: null,
      pending: false,
      refresh: async () => (await fixture.refreshSnapshot())?.acquisition ?? null,
      stopRead: {
        pending: false,
        error: null,
        run: async () => {
          events.push("stopRead");
          acqState = { ...acqState, streaming: false };
          return { ok: true, error: null, status: { ...acqState } };
        },
      },
      disconnect: {
        pending: false,
        error: null,
        run: async () => {
          events.push("disconnect");
          acqState = { connected: false, streaming: false, connection_id: null };
          return { ok: true, error: null, status: { ...acqState } };
        },
      },
      connect: {
        pending: false,
        error: null,
        run: async () => {
          events.push("connect");
          connectedOnce = true;
          connectCount += 1;
          const nextConnectionId = connectCount === 1 ? connectStatusConnectionId : `conn-${connectCount + 1}`;
          acqState = { connected: true, streaming: false, connection_id: nextConnectionId };
          engineState = { ...engineState, processor_alive: postProcessorAlive };
          runtimeStatus = {
            ...runtimeStatus,
            generation: postGeneration,
            accepted: { acquisition: connectRevision, processing: "rev-p1", engine: "eng-1" },
            applied: postApplied,
          };
          modules.acquisition.activation = { ...modules.acquisition.activation, revision: connectRevision };
          return { ok: true, error: null, value: connectRevision, status: { ...acqState } };
        },
      },
      read: {
        pending: false,
        error: null,
        run: async (req) => {
          events.push("read");
          readRequests.push(req);
          acqState = { ...acqState, streaming: true };
          return { ok: true, error: null, status: { ...acqState } };
        },
      },
    };
    const engine = {
      get data() { return engineState; },
      error: null,
      refresh: async () => engineState,
      seed: () => {},
    };
    const hooks = [];
    const sameDeps = (a, b) => !!a && !!b && a.length === b.length && a.every((v, i) => Object.is(v, b[i]));
    const renderControls = () => {
      let cursor = 0;
      const dispatcher = React.__SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED.ReactCurrentDispatcher;
      const previous = dispatcher.current;
      dispatcher.current = {
        useContext: () => english,
        useState(initial) {
          const i = cursor++;
          hooks[i] ??= { value: typeof initial === "function" ? initial() : initial };
          return [hooks[i].value, (next) => { hooks[i].value = typeof next === "function" ? next(hooks[i].value) : next; }];
        },
        useRef(initial) { return hooks[cursor++] ??= { current: initial }; },
        useCallback(cb, deps) {
          const i = cursor++;
          if (!sameDeps(hooks[i]?.deps, deps)) hooks[i] = { value: cb, deps };
          return hooks[i].value;
        },
        useEffect() {},
      };
      try { return useRuntimeControls(runtime, current, acq, engine, fixture.view().liveTelemetry); }
      finally { dispatcher.current = previous; }
    };
    const res = await renderControls().restartModule("acquisition");
    return { res, events, readRequests, getAcq: () => acqState, renderControls, acq };
  };

  try {
    // 1. Processing active + source_error -> stays connected & paused with clear reason, manual Start reading remains permissive.
    const errCase = await runReconnectCase({
      postSignal: { active_input: null, readiness: { ready: false, receipt: null }, source_error: "Sample rate 128 Hz below decoder minimum" },
    });
    assert.equal(errCase.res.ok, false);
    assert.match(errCase.res.error, /Sample rate 128 Hz below decoder minimum/);
    assert.deepEqual(errCase.events, ["stopRead", "disconnect", "connect"]);
    assert.equal(errCase.readRequests.length, 0);
    assert.deepEqual(errCase.getAcq(), { connected: true, streaming: false, connection_id: "conn-2" });
    const pausedCard = errCase.renderControls().module("acquisition");
    assert.match(pausedCard.read.error, /Sample rate 128 Hz below decoder minimum/);
    assert.equal(pausedCard.read.reason, null, "Manual Start reading remains enabled after readiness pause");
    const manualRead = await errCase.renderControls().readCurrent.run();
    assert.equal(manualRead.ok, true);
    assert.equal(errCase.readRequests.length, 1);
    assert.equal(errCase.getAcq().streaming, true);
    assert.equal(errCase.renderControls().module("acquisition").read.error, null);

    // 2. Processing active before disconnect, gone after reconnect -> stays connected & paused even with a stale receipt.
    const goneCase = await runReconnectCase({ postProcessorAlive: false });
    assert.equal(goneCase.res.ok, false);
    assert.match(goneCase.res.error, /signal processing is no longer running/i);
    assert.deepEqual(goneCase.events, ["stopRead", "disconnect", "connect"]);
    assert.equal(goneCase.getAcq().connected, true);
    assert.equal(goneCase.getAcq().streaming, false);

    // 3. Mismatched receipt fields (connection_id, generation, acquisition_revision, processing_revision) or applied mismatch -> stay paused.
    for (const [label, overrides] of [
      ["stale connection_id", { postSignal: { active_input: null, readiness: { ready: true, receipt: { generation: "gen-42", connection_id: "conn-1", acquisition_revision: "rev-2", processing_revision: "rev-p1" } }, source_error: null } }],
      ["wrong generation", { postSignal: { active_input: null, readiness: { ready: true, receipt: { generation: "gen-old", connection_id: "conn-2", acquisition_revision: "rev-2", processing_revision: "rev-p1" } }, source_error: null } }],
      ["wrong acquisition_revision", { postSignal: { active_input: null, readiness: { ready: true, receipt: { generation: "gen-42", connection_id: "conn-2", acquisition_revision: "rev-1", processing_revision: "rev-p1" } }, source_error: null } }],
      ["wrong processing_revision", { postSignal: { active_input: null, readiness: { ready: true, receipt: { generation: "gen-42", connection_id: "conn-2", acquisition_revision: "rev-2", processing_revision: "rev-p-old" } }, source_error: null } }],
      ["unready signal", { postSignal: { active_input: null, readiness: { ready: false, receipt: { generation: "gen-42", connection_id: "conn-2", acquisition_revision: "rev-2", processing_revision: "rev-p1" } }, source_error: null } }],
      ["applied acquisition mismatch", { postApplied: { acquisition: "rev-1", processing: "rev-p1", engine: "eng-1" } }],
      ["missing applied processing", { postApplied: { acquisition: "rev-2", processing: null, engine: "eng-1" } }],
      ["reused pre-disconnect connection_id", { connectStatusConnectionId: "conn-1", postSignal: { active_input: null, readiness: { ready: true, receipt: { generation: "gen-42", connection_id: "conn-1", acquisition_revision: "rev-2", processing_revision: "rev-p1" } }, source_error: null } }],
    ]) {
      const mismatch = await runReconnectCase(overrides);
      assert.equal(mismatch.res.ok, false, `${label}: must stay paused`);
      assert.match(mismatch.res.error, /processing input is not ready/i, `${label}: must report clear pause reason`);
      assert.deepEqual(mismatch.events, ["stopRead", "disconnect", "connect"], `${label}: must not call read`);
      assert.equal(mismatch.getAcq().connected, true);
      assert.equal(mismatch.getAcq().streaming, false);
    }

    // 4. Stale/null post-connect refresh recovers via one fresh snapshot fetch and resumes reading.
    const retryCase = await runReconnectCase({
      refreshSequence: [
        null,
        {
          engine: { running: true, acquisition_alive: true, processor_alive: true, stimulation_connected: false, actuation_connected: false },
          acquisition: { connected: true, streaming: false, connection_id: "conn-2" },
          runtime: { running: true, generation: "gen-42", accepted: { acquisition: "rev-2", processing: "rev-p1", engine: "eng-1" }, applied: { acquisition: "rev-2", processing: "rev-p1", engine: "eng-1" }, operations: {}, recovery: {}, errors: {} },
          signal: { active_input: null, readiness: { ready: true, receipt: { generation: "gen-42", connection_id: "conn-2", acquisition_revision: "rev-2", processing_revision: "rev-p1" } }, source_error: null },
        },
      ],
    });
    assert.equal(retryCase.res.ok, true);
    assert.deepEqual(retryCase.events, ["stopRead", "disconnect", "connect", "read"]);
    assert.deepEqual(retryCase.readRequests, [{ expected_revision: "rev-2", generation: "gen-42", connection_id: "conn-2" }]);

    // 5. Acquisition-only reconnect (Processing NOT active before disconnect) resumes reading without signal.readiness.
    const acqOnlyCase = await runReconnectCase({
      initialProcessorAlive: false,
      postProcessorAlive: false,
      postApplied: { acquisition: "rev-2", processing: null, engine: "eng-1" },
      postSignal: null,
    });
    assert.equal(acqOnlyCase.res.ok, true);
    assert.deepEqual(acqOnlyCase.events, ["stopRead", "disconnect", "connect", "read"]);
    assert.deepEqual(acqOnlyCase.readRequests, [{ expected_revision: "rev-2", generation: "gen-42", connection_id: "conn-2" }]);

    // 6. Connected but not reading before disconnect -> reconnects cleanly without calling stopRead or read.
    const idleReconnect = await runReconnectCase({
      initialStreaming: false,
      initialProcessorAlive: true,
      postSignal: { active_input: null, readiness: { ready: false, receipt: null }, source_error: "Incompatible" },
    });
    assert.equal(idleReconnect.res.ok, true);
    assert.deepEqual(idleReconnect.events, ["disconnect", "connect"]);
    assert.equal(idleReconnect.getAcq().connected, true);
    assert.equal(idleReconnect.getAcq().streaming, false);

    // 7. Processing becomes active during pre-disconnect refresh -> enters D4 gate instead of acquisition-only branch.
    const becameActiveCase = await runReconnectCase({
      initialProcessorAlive: false,
      postProcessorAlive: true,
      postSignal: { active_input: null, readiness: { ready: false, receipt: null }, source_error: "Channel mismatch" },
    });
    assert.equal(becameActiveCase.res.ok, false);
    assert.match(becameActiveCase.res.error, /Channel mismatch/);
    assert.deepEqual(becameActiveCase.events, ["stopRead", "disconnect", "connect"]);
    assert.equal(becameActiveCase.getAcq().connected, true);
    assert.equal(becameActiveCase.getAcq().streaming, false);

    // 8. Scoped reconnect pause error clears across disconnect -> replacement connection (conn-3),
    // both via module controls and when acquisition disconnect/connect bypass module().stop.
    const replacement = await runReconnectCase({
      postSignal: { active_input: null, readiness: { ready: false, receipt: null }, source_error: "Old connection error" },
    });
    assert.match(replacement.renderControls().module("acquisition").read.error, /Old connection error/);
    const stopOld = await replacement.renderControls().module("acquisition").stop.run();
    assert.equal(stopOld.ok, true);
    assert.equal(replacement.renderControls().module("acquisition").read.error, null);
    const connectNew = await replacement.renderControls().module("acquisition").start.run();
    assert.equal(connectNew.ok, true);
    assert.equal(replacement.getAcq().connection_id, "conn-3");
    assert.equal(replacement.renderControls().module("acquisition").read.error, null);

    const directReplacement = await runReconnectCase({
      postSignal: { active_input: null, readiness: { ready: false, receipt: null }, source_error: "Scoped connection error" },
    });
    assert.match(directReplacement.renderControls().module("acquisition").read.error, /Scoped connection error/);
    await directReplacement.acq.disconnect.run();
    assert.equal(directReplacement.renderControls().module("acquisition").read.error, null);
    await directReplacement.acq.connect.run();
    assert.equal(directReplacement.getAcq().connection_id, "conn-3");
    assert.equal(directReplacement.renderControls().module("acquisition").read.error, null);
  } finally {
    globalThis.document = originalDoc;
  }
});

test("delayed reconnect snapshot retry cannot override manual Start/Stop or leak across disconnect->connect", async () => {
  const originalDoc = globalThis.document;
  globalThis.document = { hidden: true };

  const runDelayedRetry = async ({ actionDuringWait, retryPayload, expectedStreaming, expectedReads }) => {
    const events = [];
    const retryGate = Promise.withResolvers();
    const retryStarted = Promise.withResolvers();
    let acqState = { connected: true, streaming: true, connection_id: "conn-1" };
    let engineState = { running: true, acquisition_alive: true, processor_alive: true, stimulation_connected: false, actuation_connected: false };
    let runtimeStatus = {
      running: true,
      generation: "gen-42",
      accepted: { acquisition: "rev-1", processing: "rev-p1", engine: "eng-1" },
      applied: { acquisition: "rev-1", processing: "rev-p1", engine: "eng-1" },
      operations: {},
      recovery: {},
      errors: {},
    };
    let connected = false;
    let postConnectRefreshes = 0;
    const fixture = projectedRuntimeFixture({
      engine: engineState,
      acquisition: acqState,
      runtime: runtimeStatus,
      signal: null,
      onRefresh: async () => {
        if (connected) {
          postConnectRefreshes += 1;
          if (postConnectRefreshes === 1) return null; // Force connRes.refreshed empty so restartModule issues retry GET.
          if (postConnectRefreshes === 2) {
            retryStarted.resolve();
            return await retryGate.promise;
          }
        }
        return {
          engine: { ...engineState },
          acquisition: { ...acqState },
          runtime: { ...runtimeStatus },
          signal: {
            active_input: null,
            readiness: {
              ready: true,
              receipt: { generation: "gen-42", connection_id: acqState.connection_id, acquisition_revision: "rev-2", processing_revision: "rev-p1" },
            },
            source_error: null,
          },
        };
      },
    });
    const runtime = {
      get status() { return runtimeStatus; },
      error: null,
      state: () => ({ inProgress: false, uncertain: false, recoveryRequired: false, blocked: false }),
      refresh: async () => (await fixture.refreshSnapshot())?.runtime ?? null,
      execute: async () => { throw new Error("unexpected execute"); },
    };
    const modules = {
      acquisition: {
        activation: {
          module: "acquisition",
          revision: "rev-1",
          settings: {},
          bindings: [{ slot: "acquisition.source", kind: "acquisition", selection: { package_id: "example.source", version: "1.0.0", contribution_id: "main" }, parameters: {} }],
        },
        ready: true,
        error: null,
        conflicted: false,
      },
      processing: { activation: { module: "processing", revision: "rev-p1", settings: {}, bindings: [] }, ready: true, error: null, conflicted: false },
      stimulation: { activation: { module: "stimulation", revision: null, settings: {}, bindings: [] }, ready: true, error: null, conflicted: false },
      actuation: { activation: { module: "actuation", revision: null, settings: {}, bindings: [] }, ready: true, error: null, conflicted: false },
    };
    const current = {
      entries: {},
      filterOrder: [],
      settings: {},
      modules,
      acknowledge: (mod, _cfg, rev) => { modules[mod].activation = { ...modules[mod].activation, revision: rev }; },
      request: (mod) => ({ expected_revision: modules[mod].activation?.revision ?? null, settings: {}, bindings: [] }),
      hasChanges: () => false,
      validationError: () => null,
    };
    const acq = {
      get data() { return acqState; },
      error: null,
      pending: false,
      refresh: async () => (await fixture.refreshSnapshot())?.acquisition ?? null,
      stopRead: {
        pending: false,
        error: null,
        run: async () => {
          events.push("stopRead");
          acqState = { ...acqState, streaming: false };
          return { ok: true, error: null, status: { ...acqState } };
        },
      },
      disconnect: {
        pending: false,
        error: null,
        run: async () => {
          events.push("disconnect");
          acqState = { connected: false, streaming: false, connection_id: null };
          return { ok: true, error: null, status: { ...acqState } };
        },
      },
      connect: {
        pending: false,
        error: null,
        run: async () => {
          events.push("connect");
          connected = true;
          acqState = { connected: true, streaming: false, connection_id: "conn-2" };
          runtimeStatus = {
            ...runtimeStatus,
            accepted: { acquisition: "rev-2", processing: "rev-p1", engine: "eng-1" },
            applied: { acquisition: "rev-2", processing: "rev-p1", engine: "eng-1" },
          };
          modules.acquisition.activation = { ...modules.acquisition.activation, revision: "rev-2" };
          return { ok: true, error: null, value: "rev-2", status: { ...acqState } };
        },
      },
      read: {
        pending: false,
        error: null,
        run: async () => {
          events.push("read");
          acqState = { ...acqState, streaming: true };
          return { ok: true, error: null, status: { ...acqState } };
        },
      },
    };
    const engine = {
      get data() { return engineState; },
      error: null,
      refresh: async () => engineState,
      seed: () => {},
    };
    const hooks = [];
    const sameDeps = (a, b) => !!a && !!b && a.length === b.length && a.every((v, i) => Object.is(v, b[i]));
    const renderControls = () => {
      let cursor = 0;
      const dispatcher = React.__SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED.ReactCurrentDispatcher;
      const previous = dispatcher.current;
      dispatcher.current = {
        useContext: () => english,
        useState(initial) {
          const i = cursor++;
          hooks[i] ??= { value: typeof initial === "function" ? initial() : initial };
          return [hooks[i].value, (next) => { hooks[i].value = typeof next === "function" ? next(hooks[i].value) : next; }];
        },
        useRef(initial) { return hooks[cursor++] ??= { current: initial }; },
        useCallback(cb, deps) {
          const i = cursor++;
          if (!sameDeps(hooks[i]?.deps, deps)) hooks[i] = { value: cb, deps };
          return hooks[i].value;
        },
        useEffect() {},
      };
      try { return useRuntimeControls(runtime, current, acq, engine, fixture.view().liveTelemetry); }
      finally { dispatcher.current = previous; }
    };

    const restartPromise = renderControls().restartModule("acquisition");
    await retryStarted.promise;
    await actionDuringWait(renderControls);
    retryGate.resolve(retryPayload);
    const restartRes = await restartPromise;
    assert.equal(restartRes.ok, false);
    assert.equal(restartRes.error, null);
    assert.equal(acqState.streaming, expectedStreaming);
    assert.equal(events.filter((item) => item === "read").length, expectedReads);
    assert.equal(renderControls().module("acquisition").read.error, null);
  };

  try {
    // A. Manual Start + manual Stop during delayed retry -> releasing ready retry MUST NOT restart reading.
    await runDelayedRetry({
      actionDuringWait: async (renderControls) => {
        assert.equal((await renderControls().readCurrent.run()).ok, true);
        assert.equal((await renderControls().stopRead.run()).ok, true);
      },
      retryPayload: {
        engine: { running: true, acquisition_alive: true, processor_alive: true, stimulation_connected: false, actuation_connected: false },
        acquisition: { connected: true, streaming: false, connection_id: "conn-2" },
        runtime: { running: true, generation: "gen-42", accepted: { acquisition: "rev-2", processing: "rev-p1", engine: "eng-1" }, applied: { acquisition: "rev-2", processing: "rev-p1", engine: "eng-1" }, operations: {}, recovery: {}, errors: {} },
        signal: { active_input: null, readiness: { ready: true, receipt: { generation: "gen-42", connection_id: "conn-2", acquisition_revision: "rev-2", processing_revision: "rev-p1" } }, source_error: null },
      },
      expectedStreaming: false,
      expectedReads: 1,
    });

    // B. Manual Start during delayed retry -> releasing unready retry MUST NOT set a false pause alert.
    await runDelayedRetry({
      actionDuringWait: async (renderControls) => {
        assert.equal((await renderControls().readCurrent.run()).ok, true);
      },
      retryPayload: {
        engine: { running: true, acquisition_alive: true, processor_alive: true, stimulation_connected: false, actuation_connected: false },
        acquisition: { connected: true, streaming: false, connection_id: "conn-2" },
        runtime: { running: true, generation: "gen-42", accepted: { acquisition: "rev-2", processing: "rev-p1", engine: "eng-1" }, applied: { acquisition: "rev-2", processing: "rev-p1", engine: "eng-1" }, operations: {}, recovery: {}, errors: {} },
        signal: { active_input: null, readiness: { ready: false, receipt: null }, source_error: "Late stale error" },
      },
      expectedStreaming: true,
      expectedReads: 1,
    });
  } finally {
    globalThis.document = originalDoc;
  }
});

test("real useAcquisition captures pre-disconnect Processing activity without intermediate renders and binds null-identity pause alerts to the first confirmed connection", async () => {
  const { useAcquisition } = await server.ssrLoadModule("/src/hooks/useAcquisition.ts");
  const originalApi = { ...api };
  const originalDoc = globalThis.document;
  globalThis.document = { hidden: true };

  const makeStack = ({
    initialProcessorAlive,
    onSnapshot,
    onConnect,
    onDisconnect,
    onStreamStart,
  }) => {
    let acqState = { connected: true, streaming: true, connection_id: "conn-1", metadata_available: false };
    let engineState = { running: true, acquisition_alive: true, processor_alive: initialProcessorAlive, stimulation_connected: false, actuation_connected: false };
    let runtimeStatus = {
      running: true,
      generation: "gen-42",
      accepted: { acquisition: "rev-1", processing: "rev-p1", engine: "eng-1" },
      applied: { acquisition: "rev-1", processing: "rev-p1", engine: "eng-1" },
      operations: {},
      recovery: {},
      errors: {},
    };
    let signalState = null;

    api.acqStreamStop = async () => { acqState = { ...acqState, streaming: false }; };
    api.acqDisconnect = async () => {
      acqState = { connected: false, streaming: false, connection_id: null, metadata_available: false };
      onDisconnect?.({ setEngine: (next) => { engineState = next; } });
    };
    api.acqConnect = async (body) => {
      const next = onConnect({ body, setAcq: (v) => { acqState = v; }, setEngine: (v) => { engineState = v; }, setRuntime: (v) => { runtimeStatus = v; }, setSignal: (v) => { signalState = v; } });
      return {
        status: "succeeded",
        module: "acquisition",
        operation_id: body.operation_id,
        affected_modules: ["acquisition"],
        target_revisions: { acquisition: next.revision },
        result: { configuration_applied: true },
      };
    };
    api.acqStreamStart = async (req) => {
      onStreamStart(req);
      acqState = { ...acqState, streaming: true };
    };

    const fixture = projectedRuntimeFixture({
      engine: engineState,
      acquisition: acqState,
      runtime: runtimeStatus,
      signal: signalState,
      onRefresh: async () => onSnapshot({
        getState: () => ({ engine: engineState, acquisition: acqState, runtime: runtimeStatus, signal: signalState }),
        setEngine: (v) => { engineState = v; },
        setAcq: (v) => { acqState = v; },
        setRuntime: (v) => { runtimeStatus = v; },
        setSignal: (v) => { signalState = v; },
      }),
    });
    const modules = {
      acquisition: {
        activation: {
          module: "acquisition",
          revision: "rev-1",
          settings: {},
          bindings: [{ slot: "acquisition.source", kind: "acquisition", selection: { package_id: "example.source", version: "1.0.0", contribution_id: "main" }, parameters: {} }],
        },
        ready: true,
        error: null,
        conflicted: false,
      },
      processing: { activation: { module: "processing", revision: "rev-p1", settings: {}, bindings: [] }, ready: true, error: null, conflicted: false },
      stimulation: { activation: { module: "stimulation", revision: null, settings: {}, bindings: [] }, ready: true, error: null, conflicted: false },
      actuation: { activation: { module: "actuation", revision: null, settings: {}, bindings: [] }, ready: true, error: null, conflicted: false },
    };
    const current = {
      entries: {},
      filterOrder: [],
      settings: {},
      modules,
      acknowledge: (mod, _cfg, rev) => { modules[mod].activation = { ...modules[mod].activation, revision: rev }; },
      request: (mod) => ({ expected_revision: modules[mod].activation?.revision ?? null, settings: {}, bindings: [] }),
      hasChanges: () => false,
      validationError: () => null,
    };
    const runtime = {
      get status() { return runtimeStatus; },
      error: null,
      state: () => ({ inProgress: false, uncertain: false, recoveryRequired: false, blocked: false }),
      refresh: async () => (await fixture.refreshSnapshot())?.runtime ?? null,
      execute: async (mod, configuration, send, onApplied) => {
        const op = await send({ operation_id: `op-${mod}`, configuration });
        if (op?.result?.configuration_applied) onApplied?.(op);
        return op;
      },
    };

    const hooks = [];
    const effectCleanups = [];
    const sameDeps = (a, b) => !!a && !!b && a.length === b.length && a.every((v, i) => Object.is(v, b[i]));
    const render = () => {
      let cursor = 0;
      const pendingEffects = [];
      const dispatcher = React.__SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED.ReactCurrentDispatcher;
      const previous = dispatcher.current;
      dispatcher.current = {
        useContext: () => english,
        useState(initial) {
          const i = cursor++;
          hooks[i] ??= { value: typeof initial === "function" ? initial() : initial };
          return [hooks[i].value, (next) => { hooks[i].value = typeof next === "function" ? next(hooks[i].value) : next; }];
        },
        useRef(initial) { return hooks[cursor++] ??= { current: initial }; },
        useCallback(cb, deps) {
          const i = cursor++;
          if (!sameDeps(hooks[i]?.deps, deps)) hooks[i] = { value: cb, deps };
          return hooks[i].value;
        },
        useEffect(fn, deps) {
          const i = cursor++;
          if (!deps || !sameDeps(hooks[i]?.deps, deps)) {
            hooks[i] = { deps };
            pendingEffects.push(() => {
              effectCleanups[i]?.();
              effectCleanups[i] = fn();
            });
          }
        },
      };
      let out;
      try {
        const v = fixture.view();
        const acq = useAcquisition(runtime, current, v.acquisition);
        const controls = useRuntimeControls(runtime, current, acq, v.engine, v.liveTelemetry);
        out = { acq, controls };
      } finally {
        dispatcher.current = previous;
      }
      for (const fn of pendingEffects) fn();
      return out;
    };
    return { render, fixture, cleanup: () => { for (const fn of effectCleanups) fn?.(); } };
  };

  try {
    // 1. Batched-render pre-disconnect Processing transition:
    // Processing is false at start and after stopRead, becomes true ONLY in the pre-disconnect GET,
    // and stops again during acqDisconnect with ZERO intermediate React renders.
    let refreshNum = 0;
    const reads1 = [];
    const s1 = makeStack({
      initialProcessorAlive: false,
      onSnapshot: ({ getState, setEngine }) => {
        refreshNum += 1;
        // Refresh #1 (stopRead finally in useAcquisition) and #2 (stopRead finally in useRuntimeControls): proc=false.
        // Refresh #3 (pre-disconnect GET inside useAcquisition.disconnect): proc=true!
        if (refreshNum === 3) {
          setEngine({ ...getState().engine, processor_alive: true });
        }
        return { ...getState() };
      },
      onDisconnect: ({ setEngine }) => {
        // Processing stops again immediately during disconnect before connect finishes.
        setEngine({ running: true, acquisition_alive: true, processor_alive: false, stimulation_connected: false, actuation_connected: false });
      },
      onConnect: ({ setAcq, setRuntime }) => {
        setAcq({ connected: true, streaming: false, connection_id: "conn-2", metadata_available: false });
        setRuntime({
          running: true,
          generation: "gen-42",
          accepted: { acquisition: "rev-2", processing: "rev-p1", engine: "eng-1" },
          applied: { acquisition: "rev-2", processing: "rev-p1", engine: "eng-1" },
          operations: {},
          recovery: {},
          errors: {},
        });
        return { revision: "rev-2" };
      },
      onStreamStart: (req) => reads1.push(req),
    });
    try {
      const res = await s1.render().controls.restartModule("acquisition");
      assert.equal(res.ok, false);
      assert.match(res.error, /signal processing is no longer running/i);
      assert.equal(reads1.length, 0, "Must not resume reading via acquisition-only branch");
    } finally {
      s1.cleanup();
    }

    // 2. All post-connect refreshes fail (null pause connectionId) -> binds to first confirmed conn-2
    // and clears on direct disconnect -> replacement conn-3 within the same generation.
    let failPostConnect = false;
    let connCount = 0;
    const s2 = makeStack({
      initialProcessorAlive: true,
      onSnapshot: ({ getState }) => (failPostConnect ? null : { ...getState() }),
      onConnect: ({ setAcq, setRuntime }) => {
        connCount += 1;
        failPostConnect = connCount === 1;
        const cid = connCount === 1 ? "conn-2" : "conn-3";
        const rev = connCount === 1 ? "rev-2" : "rev-3";
        setAcq({ connected: true, streaming: false, connection_id: cid, metadata_available: false });
        setRuntime({
          running: true,
          generation: "gen-42",
          accepted: { acquisition: rev, processing: "rev-p1", engine: "eng-1" },
          applied: { acquisition: rev, processing: "rev-p1", engine: "eng-1" },
          operations: {},
          recovery: {},
          errors: {},
        });
        return { revision: rev };
      },
      onStreamStart: () => {},
    });
    try {
      const paused = await s2.render().controls.restartModule("acquisition");
      assert.equal(paused.ok, false);
      assert.match(paused.error, /processing input is not ready/i);
      // Before conn-2 arrives in the projection, snapshot still shows disconnected -> no alert yet.
      assert.equal(s2.render().controls.module("acquisition").read.error, null);
      // First confirmed post-disconnect connection (conn-2) arrives -> binds pause alert to conn-2.
      failPostConnect = false;
      await s2.fixture.refreshSnapshot();
      assert.match(s2.render().controls.module("acquisition").read.error, /processing input is not ready/i);
      // Direct disconnect + direct replacement connection (conn-3) within same generation clears alert.
      await s2.render().acq.disconnect.run();
      assert.equal(s2.render().controls.module("acquisition").read.error, null);
      await s2.render().acq.connect.run({ expected_revision: "rev-2", settings: {}, bindings: [] });
      assert.equal(s2.fixture.snapshot.acquisition.connection_id, "conn-3");
      assert.equal(s2.render().controls.module("acquisition").read.error, null);
    } finally {
      s2.cleanup();
    }

    // 3. Processing activates during connect AND connectCurrent's final refresh (#6) returns null:
    // must fetch a fresh snapshot before selecting the acquisition-only branch and pause on readiness error.
    let refresh3 = 0;
    const reads3 = [];
    const s3 = makeStack({
      initialProcessorAlive: false,
      onSnapshot: ({ getState }) => {
        refresh3 += 1;
        if (refresh3 === 6) return null;
        return { ...getState() };
      },
      onConnect: ({ setAcq, setEngine, setRuntime, setSignal }) => {
        setAcq({ connected: true, streaming: false, connection_id: "conn-2", metadata_available: false });
        setEngine({ running: true, acquisition_alive: true, processor_alive: true, stimulation_connected: false, actuation_connected: false });
        setRuntime({
          running: true,
          generation: "gen-42",
          accepted: { acquisition: "rev-2", processing: "rev-p1", engine: "eng-1" },
          applied: { acquisition: "rev-2", processing: "rev-p1", engine: "eng-1" },
          operations: {},
          recovery: {},
          errors: {},
        });
        setSignal({ active_input: null, readiness: { ready: false, receipt: null }, source_error: "Channel mismatch" });
        return { revision: "rev-2" };
      },
      onStreamStart: (req) => reads3.push(req),
    });
    try {
      const res3 = await s3.render().controls.restartModule("acquisition");
      assert.equal(res3.ok, false);
      assert.match(res3.error, /Channel mismatch/);
      assert.equal(reads3.length, 0);
      assert.match(s3.render().controls.module("acquisition").read.error, /Channel mismatch/);
    } finally {
      s3.cleanup();
    }

    // 4. Stale streaming snapshot from previous conn-1 on retry #7 after failed refresh #6
    // must NOT falsely return ok:true; it must pause with reconnectInputNotReady and surface the alert on conn-2.
    let refresh4 = 0;
    const reads4 = [];
    let initialSnap4 = null;
    const s4 = makeStack({
      initialProcessorAlive: true,
      onSnapshot: ({ getState }) => {
        refresh4 += 1;
        if (refresh4 === 6) return null;
        if (refresh4 === 7) return structuredClone(initialSnap4);
        return { ...getState() };
      },
      onConnect: ({ setAcq, setEngine, setRuntime, setSignal }) => {
        setAcq({ connected: true, streaming: false, connection_id: "conn-2", metadata_available: false });
        setEngine({ running: true, acquisition_alive: true, processor_alive: true, stimulation_connected: false, actuation_connected: false });
        setRuntime({
          running: true,
          generation: "gen-42",
          accepted: { acquisition: "rev-2", processing: "rev-p1", engine: "eng-1" },
          applied: { acquisition: "rev-2", processing: "rev-p1", engine: "eng-1" },
          operations: {},
          recovery: {},
          errors: {},
        });
        setSignal({ active_input: null, readiness: { ready: false, receipt: null }, source_error: "Channel mismatch" });
        return { revision: "rev-2" };
      },
      onStreamStart: (req) => reads4.push(req),
    });
    try {
      initialSnap4 = structuredClone(s4.fixture.snapshot);
      const res4 = await s4.render().controls.restartModule("acquisition");
      assert.equal(res4.ok, false);
      assert.match(res4.error, /processing input is not ready/i);
      assert.equal(reads4.length, 0);
      await s4.fixture.refreshSnapshot();
      assert.match(s4.render().controls.module("acquisition").read.error, /processing input is not ready/i);
    } finally {
      s4.cleanup();
    }
  } finally {
    Object.assign(api, originalApi);
    globalThis.document = originalDoc;
  }
});

test("TopBar opens Preflight checklist without calling runner when no module is ready, but starts partial configurations", async () => {
  const walk = (node) => (Array.isArray(node) ? node.flatMap(walk) : React.isValidElement(node) ? [node, ...walk(node.props.children)] : []);
  const runCase = async (entries) => {
    const startCalls = [];
    const ctx = makeRunnerContext({ entries });
    ctx.current.validationError = () => null;
    ctx.runtimeControls.readyFor = () => true;
    const runner = {
      phase: "idle",
      progress: null,
      failures: [],
      skipped: [],
      notice: null,
      anyRunning: false,
      startSession: async () => { startCalls.push("start"); return { planned: 1, ok: true }; },
      stopSession: async () => {},
      dismissFailures: () => {},
    };
    const hooks = [];
    const renderTopBar = () => {
      let cursor = 0;
      let ctxCall = 0;
      const fullCtx = { ...ctx, runner };
      const dispatcher = React.__SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED.ReactCurrentDispatcher;
      const previous = dispatcher.current;
      dispatcher.current = {
        useContext: () => {
          ctxCall += 1;
          // TopBar calls useI18n (1), useConsole (2), then usePreflight calls useI18n (3), useConsole (4).
          return ctxCall % 2 === 1 ? english : fullCtx;
        },
        useState(initial) {
          const i = cursor++;
          hooks[i] ??= { value: typeof initial === "function" ? initial() : initial };
          return [hooks[i].value, (next) => { hooks[i].value = typeof next === "function" ? next(hooks[i].value) : next; }];
        },
      };
      try {
        return TopBar({
          onConfigureModule: () => {},
        });
      } finally {
        dispatcher.current = previous;
      }
    };
    let tree = renderTopBar();
    const startBtn = walk(tree).find((e) => e.type === "button" && e.props.className === "primary");
    await startBtn.props.onClick();
    tree = renderTopBar();
    const popover = walk(tree).find((e) => e.type?.name === "PreflightPopover");
    return { startCalls, preflightOpen: popover.props.open };
  };

  // Unconfigured session: opens preflight popover, calls zero start APIs.
  const empty = await runCase({});
  assert.deepEqual(empty.startCalls, []);
  assert.equal(empty.preflightOpen, true);

  // Partial configuration (stimulation only): allows one-click start without blocking.
  const partial = await runCase({
    "stimulation.paradigm": { selection: { package_id: "p", contribution_id: "c", version: "1.0.0" }, parameters: {} },
  });
  assert.deepEqual(partial.startCalls, ["start"]);
  assert.equal(partial.preflightOpen, false);
});
