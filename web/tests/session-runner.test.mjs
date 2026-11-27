/** Unit tests for one-click Session orchestration: parallel tracks, failure isolation, retry, and stop. */
import assert from "node:assert/strict";
import { after, test } from "node:test";
import { createServer } from "vite";

const server = await createServer({ server: { middlewareMode: true, hmr: false, ws: false, watch: null } });
after(() => server.close());

const { executeSessionStart, executeSessionStop } = await server.ssrLoadModule("/src/domain/session-runner.ts");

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
