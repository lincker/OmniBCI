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

test("stimulation running before engine reports waitingForEngine until engine_linked is true", () => {
  const base = (engineLinked) =>
    deriveModuleState({
      name: "stimulation",
      engine: { data: { running: engineLinked, acquisition_alive: false, processor_alive: false, stimulation_connected: engineLinked, actuation_connected: false }, error: null },
      acquisition: { data: null, error: null, readPending: false, stopReadPending: false },
      stimulation: {
        data: { active: true, connected: true, engine_linked: engineLinked, process_alive: true, paradigm: "OmniBCI.classic40SSVEP/default" },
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
        bindings: [{ slot: "stimulation.paradigm", kind: "paradigm", selection: { package_id: "OmniBCI.classic40SSVEP", contribution_id: "default", version: "0.1.0" }, parameters: {} }],
      },
      bindings: [{ slot: "stimulation.paradigm", selection: { package_id: "OmniBCI.classic40SSVEP", contribution_id: "default", version: "0.1.0" }, parameters: {} }],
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

test("pipeline overview derives nextStep, optional actuation, and engineNext accurately", () => {
  const idle = {
    active: false, connected: false, reading: false, readingLabel: "Not reading",
    status: "Stopped", progress: null, startPending: false, stopPending: false, hasError: false,
  };
  const stopped = derivePipelineOverview({
    engineAvailable: true,
    engineRunning: false,
    configuredByModule: { acquisition: true, processing: true, stimulation: true, actuation: false },
    modules: { acquisition: idle, processing: idle, stimulation: idle, actuation: idle },
    t,
  });
  assert.equal(stopped.engineNext, true);
  assert.equal(stopped.nextStep, null);
  assert.equal(stopped.steps.find((s) => s.id === "actuation").phase, "unconfigured");

  const midRun = derivePipelineOverview({
    engineAvailable: true,
    engineRunning: true,
    configuredByModule: { acquisition: true, processing: true, stimulation: true, actuation: false },
    modules: {
      acquisition: { ...idle, active: true, connected: true, reading: true, readingLabel: "Reading" },
      processing: idle,
      stimulation: { ...idle, active: true, connected: true, waitingForEngine: false },
      actuation: idle,
    },
    t,
  });
  assert.equal(midRun.engineNext, false);
  assert.equal(midRun.nextStep, "processing");
  assert.equal(midRun.allDone, false);
});

test("preflight report flags missing recording paths and treats unconfigured actuation as optional", () => {
  const report = derivePreflightReport({
    readyByModule: { acquisition: true, processing: true, stimulation: true, actuation: true },
    bindingsByModule: {
      acquisition: [{
        slot: "acquisition.source",
        selection: { package_id: "OmniBCI.file_reader", contribution_id: "default", version: "0.1.0" },
        parameters: { data_file_path: "   " },
      }],
      processing: [
        { slot: "processing.decoder", selection: { package_id: "OmniBCI.classic40_cca", contribution_id: "default", version: "0.1.0" }, parameters: {} },
        { slot: "processing.epoch_detector", selection: { package_id: "OmniBCI.epoch", contribution_id: "default", version: "0.1.0" }, parameters: {} },
      ],
      stimulation: [
        { slot: "stimulation.paradigm", selection: { package_id: "OmniBCI.classic40SSVEP", contribution_id: "default", version: "0.1.0" }, parameters: {} },
      ],
      actuation: [],
    },
    entries: {},
    settings: {},
    validationError: () => null,
    t,
  });

  assert.equal(recordingPathMissing({ selection: { package_id: "OmniBCI.file_reader" }, parameters: { data_file_path: "" } }), true);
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

test("domain validators run without loading React components or CSS modules", () => {
  assert.equal(
    loadedBeforeI18n.some((id) => /react|SchemaForm|ProcessingInput|\.css/i.test(id)),
    false,
    `Unexpected UI/CSS modules loaded by domain: ${loadedBeforeI18n.join(", ")}`,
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
});
