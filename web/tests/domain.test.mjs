/** Pure domain derivation tests (zero React dependencies). */
import assert from "node:assert/strict";
import { after, test } from "node:test";
import { createServer } from "vite";

const server = await createServer({ server: { middlewareMode: true, hmr: false, ws: false, watch: null } });
after(() => server.close());

const {
  buildTrialBatch,
  deriveModuleState,
  derivePipelineOverview,
  derivePreflightReport,
  isIndependentModule,
  moduleActivity,
  processingInputErrors,
  recordingPathMissing,
  schemaErrors,
} = await server.ssrLoadModule("/src/domain/index.ts");

const loadedBeforeI18n = [...server.moduleGraph.idToModuleMap.keys()];
const { translate } = await server.ssrLoadModule("/src/i18n.tsx");

const t = (key, params) => translate("en", key, params);

test("independent output classification separates stimulation/actuation from engine workers", () => {
  assert.equal(isIndependentModule("stimulation"), true);
  assert.equal(isIndependentModule("actuation"), true);
  assert.equal(isIndependentModule("acquisition"), false);
  assert.equal(isIndependentModule("processing"), false);
});

test("moduleActivity aligns active, started, connected, and stoppable across all module edge cases", () => {
  // External stimulation connected but not yet enabled: not active/started (can start), but stoppable.
  assert.deepEqual(
    moduleActivity("stimulation", {
      stimulation: { active: false, connected: true, process_alive: false, engine_linked: false, paradigm: null },
    }),
    { active: false, started: false, connected: true, stoppable: true },
  );
  // Managed stimulation launching (process alive, active=true, waiting for peer connect): started & stoppable, not yet active.
  assert.deepEqual(
    moduleActivity("stimulation", {
      stimulation: { active: true, connected: false, process_alive: true, engine_linked: false, paradigm: "p" },
    }),
    { active: false, started: true, connected: false, stoppable: true },
  );
  // Prepared external actuation: stoppable but not started.
  assert.deepEqual(
    moduleActivity("actuation", {
      actuation: { active: false, connected: false, process_alive: false, engine_linked: false, effector: null },
      runtimeStatus: { running: false, generation: null, accepted: {}, applied: null, operations: {}, recovery: {}, errors: {}, actuation_state: "prepared" },
    }),
    { active: false, started: false, connected: false, stoppable: true },
  );
  // Acquisition connected while engine stopped: connected & stoppable, not active.
  assert.deepEqual(
    moduleActivity("acquisition", {
      engine: { running: false, acquisition_alive: true, processor_alive: false },
      acquisition: { connected: true, streaming: false, connection_id: "c1" },
    }),
    { active: false, started: false, connected: true, stoppable: true },
  );
  // Processing active only when both engine running and processor_alive.
  assert.deepEqual(
    moduleActivity("processing", {
      engine: { running: true, acquisition_alive: true, processor_alive: true },
    }),
    { active: true, started: true, connected: true, stoppable: true },
  );
});

test("stimulation running before engine reports waitingForEngine until engine_linked is true", () => {
  const base = (engineLinked) =>
    deriveModuleState({
      name: "stimulation",
      engine: { data: { running: engineLinked, acquisition_alive: false, processor_alive: false, stimulation_connected: engineLinked, actuation_connected: false }, error: null },
      acquisition: { data: null, error: null, readPending: false, stopReadPending: false },
      stimulation: {
        data: { active: true, connected: true, engine_linked: engineLinked, process_alive: true, paradigm: "omnibci.classic40_ssvep/default" },
        error: null,
      },
      actuation: { data: null, error: null, readPending: false, stopReadPending: false },
      runtimeStatus: {
        running: engineLinked,
        generation: engineLinked ? "gen-1" : null,
        accepted: { engine: null, acquisition: null, processing: null, stimulation: "rev-1", actuation: null },
        applied: { engine: null, acquisition: null, processing: null, stimulation: "rev-1", actuation: null },
        operations: {},
        recovery: {},
        errors: {},
      },
      runtimeError: null,
      runtimeState: { inProgress: false, uncertain: false, recoveryRequired: false },
      accepted: {
        module: "stimulation",
        revision: "rev-1",
        settings: {},
        bindings: [{ slot: "stimulation.paradigm", kind: "paradigm", selection: { package_id: "omnibci.classic40_ssvep", contribution_id: "default", version: "0.1.0" }, parameters: {} }],
      },
      bindings: [{ slot: "stimulation.paradigm", selection: { package_id: "omnibci.classic40_ssvep", contribution_id: "default", version: "0.1.0" }, parameters: {} }],
      entries: {},
      settings: {},
      changed: false,
      readyForModule: true,
      matchesApplied: true,
      matchesAccepted: true,
      currentReason: null,
      moduleValidationError: null,
      operationReason: () => null,
      pendingModule: false,
      enginePending: false,
      startPending: false,
      stopPending: false,
      readActionPending: false,
      stopReadActionPending: false,
      t,
    });

  const standalone = base(false);
  assert.equal(standalone.active, true);
  assert.equal(standalone.waitingForEngine, true);
  assert.equal(standalone.restartNeeded, false);

  const linked = base(true);
  assert.equal(linked.waitingForEngine, false);
  assert.equal(linked.engineLinked, true);
});

test("deriveModuleState covers acquisition, processing, and independent output action states", () => {
  const baseInput = (overrides) => ({
    name: "acquisition",
    engine: { data: { running: true, acquisition_alive: true, processor_alive: false, stimulation_connected: false, actuation_connected: false }, error: null },
    acquisition: { data: { connected: true, streaming: true, connection_id: "c1" }, error: null, readPending: false, stopReadPending: false },
    stimulation: { data: { active: false, connected: false, engine_linked: false, process_alive: false, paradigm: null }, error: null },
    actuation: { data: { active: false, connected: false, engine_linked: false, process_alive: false, effector: null }, error: null },
    runtimeStatus: {
      running: true,
      generation: "g1",
      accepted: { engine: null, acquisition: "r1", processing: "r1", stimulation: "r1", actuation: "r1" },
      applied: { engine: null, acquisition: "r1", processing: "r1", stimulation: "r1", actuation: "r1" },
      operations: {},
      recovery: {},
      errors: {},
    },
    runtimeError: null,
    runtimeState: { inProgress: false, uncertain: false, recoveryRequired: false },
    accepted: { module: "acquisition", revision: "r1", settings: {}, bindings: [] },
    bindings: [],
    entries: {},
    settings: {},
    changed: false,
    readyForModule: true,
    matchesApplied: true,
    matchesAccepted: true,
    currentReason: null,
    moduleValidationError: null,
    operationReason: () => null,
    pendingModule: false,
    enginePending: false,
    startPending: false,
    stopPending: false,
    readActionPending: false,
    stopReadActionPending: false,
    t,
    ...overrides,
  });

  const cases = [
    {
      label: "acquisition streaming blocks disconnect until stop reading and flags restartNeeded when edited",
      input: baseInput({
        name: "acquisition",
        bindings: [{ slot: "acquisition.source", selection: { package_id: "omnibci.file_reader", contribution_id: "default", version: "0.1.0" }, parameters: { data_file_path: "/a.cnt" } }],
        changed: true,
      }),
      expect: {
        startLabel: "run.connect",
        stopLabel: "run.disconnect",
        startReason: t("run.reason.alreadyConnected"),
        stopReason: t("run.reason.stopReading"),
        readReason: t("run.reason.alreadyReading"),
        stopReadReason: null,
        restartNeeded: true,
        reading: true,
      },
    },
    {
      label: "processing missing epoch detector explains missing detector and disables stop when idle",
      input: baseInput({
        name: "processing",
        bindings: [{ slot: "processing.decoder", selection: { package_id: "omnibci.classic40_cca", contribution_id: "default", version: "0.1.0" }, parameters: {} }],
      }),
      expect: {
        startLabel: "run.startProcessing",
        stopLabel: "run.stopProcessing",
        startReason: t("run.reason.missingDetector"),
        stopReason: t("run.reason.processingStopped"),
        restartNeeded: false,
      },
    },
    {
      label: "external stimulation connected but inactive offers Enable stimulation and Stop stimulation",
      input: baseInput({
        name: "stimulation",
        stimulation: { data: { active: false, connected: true, engine_linked: false, process_alive: false, paradigm: null }, error: null },
        bindings: [{ slot: "stimulation.paradigm", selection: { package_id: "omnibci.classic40_ssvep", contribution_id: "default", version: "0.1.0" }, parameters: {} }],
        settings: { stimulation: { "STIMULATION.auto_spawn": false } },
      }),
      expect: {
        startLabel: "run.enableStimulation",
        stopLabel: "run.stopStimulation",
        startReason: null,
        stopReason: null,
        status: t("runtime.connected"),
      },
    },
    {
      label: "external actuation not connected offers Prepare external actuation when effector is selected",
      input: baseInput({
        name: "actuation",
        bindings: [{ slot: "actuation.effector", selection: { package_id: "omnibci.log_effector", contribution_id: "default", version: "0.1.0" }, parameters: {} }],
        settings: { actuation: { "ACTUATION.auto_spawn": false } },
      }),
      expect: {
        startLabel: "run.prepareExternalActuation",
        stopLabel: "run.stopActuation",
        startReason: null,
        stopReason: t("run.reason.actuationStopped"),
      },
    },
  ];

  for (const item of cases) {
    const derived = deriveModuleState(item.input);
    for (const [key, expected] of Object.entries(item.expect)) {
      assert.equal(derived[key], expected, `${item.label} -> ${key}`);
    }
  }
});

test("pipeline overview derives step phases and optional actuation accurately", () => {
  const idle = {
    active: false, connected: false, reading: false, readingLabel: "Not reading",
    status: "Stopped", progress: null, startPending: false, stopPending: false, hasError: false,
  };
  const stopped = derivePipelineOverview({
    configuredByModule: { acquisition: true, processing: true, stimulation: true, actuation: false },
    modules: { acquisition: idle, processing: idle, stimulation: idle, actuation: idle },
    t,
  });
  assert.equal(stopped.steps.find((s) => s.id === "actuation").phase, "unconfigured");
  assert.equal(stopped.steps.find((s) => s.id === "acquisition").phase, "waiting");

  const midRun = derivePipelineOverview({
    configuredByModule: { acquisition: true, processing: true, stimulation: true, actuation: false },
    modules: {
      acquisition: { ...idle, active: true, connected: true, reading: true, readingLabel: "Reading" },
      processing: idle,
      stimulation: { ...idle, active: true, connected: true, waitingForEngine: false },
      actuation: idle,
    },
    t,
  });
  assert.equal(midRun.steps.find((s) => s.id === "acquisition").phase, "done");
  assert.equal(midRun.steps.find((s) => s.id === "processing").phase, "waiting");
  assert.equal(midRun.steps.find((s) => s.id === "stimulation").phase, "done");
});

test("preflight report flags missing recording paths and treats unconfigured actuation as optional", () => {
  const report = derivePreflightReport({
    readyByModule: { acquisition: true, processing: true, stimulation: true, actuation: true },
    bindingsByModule: {
      acquisition: [{
        slot: "acquisition.source",
        selection: { package_id: "omnibci.file_reader", contribution_id: "default", version: "0.1.0" },
        parameters: { data_file_path: "   " },
      }],
      processing: [
        { slot: "processing.decoder", selection: { package_id: "omnibci.classic40_cca", contribution_id: "default", version: "0.1.0" }, parameters: {} },
        { slot: "processing.epoch_detector", selection: { package_id: "omnibci.epoch", contribution_id: "default", version: "0.1.0" }, parameters: {} },
      ],
      stimulation: [
        { slot: "stimulation.paradigm", selection: { package_id: "omnibci.classic40_ssvep", contribution_id: "default", version: "0.1.0" }, parameters: {} },
      ],
      actuation: [],
    },
    entries: {},
    settings: {},
    validationError: () => null,
    t,
  });

  assert.equal(recordingPathMissing({ selection: { package_id: "omnibci.file_reader" }, parameters: { data_file_path: "" } }), true);
  assert.equal(report.requiredCount, 3);
  assert.equal(report.readyCount, 2);
  assert.equal(report.allReady, false);
  assert.equal(report.items.find((i) => i.id === "acquisition").status, "missing");
  assert.equal(report.items.find((i) => i.id === "actuation").status, "optional");
});

test("buildTrialBatch expands target sequences across repetitions and rejects invalid inputs", () => {
  const controls = {
    targets: { field: "trial_params", payload_key: "target_id", type: "int", min: 1, max: 40, default_sequence: "1-3" },
    reps: { field: "n_trials", type: "int", min: 1, max: 100, default: 2 },
  };
  const valid = buildTrialBatch(controls, { targets: "1-2, 5", reps: "2" });
  assert.equal(valid.ok, true);
  assert.equal(valid.n_trials, 6);
  assert.deepEqual(valid.trial_params, [
    { target_id: 1 }, { target_id: 2 }, { target_id: 5 },
    { target_id: 1 }, { target_id: 2 }, { target_id: 5 },
  ]);

  assert.deepEqual(buildTrialBatch(controls, { targets: "99", reps: "1" }), { ok: false, error: "sequence" });
  assert.deepEqual(buildTrialBatch(controls, { targets: "1", reps: "0" }), { ok: false, error: { name: "reps", label: "reps" } });
});

test("domain validators run without loading React components, hooks, or CSS modules", () => {
  assert.equal(
    loadedBeforeI18n.some((id) => /react|SchemaForm|ProcessingInput|\/src\/hooks\/|\.css/i.test(id)),
    false,
    `Unexpected UI/hooks/CSS modules loaded by domain: ${loadedBeforeI18n.join(", ")}`,
  );

  const schema = {
    type: "object",
    required: ["port"],
    properties: { port: { type: "integer", title: "TCP port", minimum: 1, maximum: 65535 } },
  };
  assert.deepEqual(schemaErrors(schema, { port: 8000 }, t), []);
  assert.match(schemaErrors(schema, { port: 0 }, t)[0], /TCP port.*minimum is 1/);

  assert.deepEqual(
    processingInputErrors(
      { schema_version: 2, outputs: [{ name: "C3", source_channel_id: "ch-1" }, { name: "C3", source_channel_id: "ch-2" }] },
      t,
    ),
    [t("processing.uniqueNames")],
  );

  const pathSchema = {
    type: "object",
    properties: { data_file_path: { type: "string", title: "Recording path", format: "path" } },
  };
  assert.deepEqual(schemaErrors(pathSchema, { data_file_path: "" }, t), []);
  assert.deepEqual(schemaErrors(pathSchema, { data_file_path: "data/run.cnt" }, t), []);
  assert.match(schemaErrors(pathSchema, { data_file_path: "   \t" }, t)[0], /whitespace/);
});
