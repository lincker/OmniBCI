/** Verify ConfigDrawer, PresetBar, and editorFromProfile preset lifecycle. */
import assert from "node:assert/strict";
import { after, test } from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";
import { moduleConfiguration, revisionMap, runtimeController } from "./module-fixtures.mjs";

const server = await createServer({ server: { middlewareMode: true, hmr: false, ws: false, watch: null } });
after(() => server.close());

const { I18nProvider, translate } = await server.ssrLoadModule("/src/i18n.tsx");
const { ConsoleProvider } = await server.ssrLoadModule("/src/app/ConsoleProvider.tsx");
const { pluginConfigApi } = await server.ssrLoadModule("/src/api/plugin-config.ts");
const { ConfigDrawer } = await server.ssrLoadModule("/src/features/session/ConfigDrawer.tsx");
const { editorFromProfile, MODULE_SLOTS, useDrawerCatalog } = await server.ssrLoadModule("/src/features/session/useDrawerCatalog.ts");

const sampleDef = {
  kind: "acquisition",
  label: "File Playback",
  available: true,
  selection: { package_id: "OmniBCI.file_reader", contribution_id: "default", version: "0.1.0" },
  schema: {
    type: "object",
    required: ["data_file_path"],
    properties: { data_file_path: { type: "string", default: "", "x-widget": "file-path" } },
  },
};

test("editorFromProfile initializes clean schema defaults and clones saved preset values", () => {
  const fresh = editorFromProfile(undefined, [sampleDef], undefined, []);
  assert.equal(fresh.sourceOrigin, "new");
  assert.equal(fresh.profile, null);
  assert.deepEqual(fresh.selection, sampleDef.selection);
  assert.deepEqual(fresh.parameters, { data_file_path: "" });

  const profile = {
    format_version: 2,
    profile_id: "prof-1",
    name: "Lab Replay",
    kind: "acquisition",
    revision: 3,
    selection: sampleDef.selection,
    parameters: { data_file_path: "/data/s01.cnt" },
  };
  const loaded = editorFromProfile(profile, [sampleDef]);
  assert.equal(loaded.sourceOrigin, "profile");
  assert.equal(loaded.name, "Lab Replay");
  assert.deepEqual(loaded.parameters, { data_file_path: "/data/s01.cnt" });
  assert.equal(loaded.available, true);
});

test("MODULE_SLOTS exposes processing and stimulation multi-slot tabs cleanly", () => {
  assert.deepEqual(MODULE_SLOTS.processing.map((s) => s.slot), [
    "processing.decoder",
    "processing.epoch_detector",
    "processing.filters",
  ]);
  assert.deepEqual(MODULE_SLOTS.stimulation.map((s) => s.slot), [
    "stimulation.paradigm",
    "stimulation.trigger",
  ]);
});

test("ConfigDrawer renders slot tabs, preset bar, and inline module runtime controls", () => {
  const modConfig = moduleConfiguration();
  const runtime = runtimeController({ accepted: revisionMap(null), applied: null });
  const stubAction = { pending: false, error: null, label: "Start", reason: null, run: async () => {} };
  const consoleVal = {
    connected: true,
    engine: { data: { running: false }, error: null, refresh: async () => {} },
    runtime,
    current: {
      entries: {},
      filterOrder: [],
      settings: {},
      modules: Object.fromEntries(
        ["acquisition", "processing", "stimulation", "actuation"].map((m) => [
          m,
          { activation: modConfig.modules[m], ready: true, error: null },
        ]),
      ),
      dirty: false,
      get: () => undefined,
      set: () => {},
      setFilterOrder: () => {},
      setSetting: () => {},
      acknowledge: () => {},
      request: () => ({ settings: {}, bindings: [], expected_revision: null }),
      hasChanges: () => false,
      validationError: () => null,
      reload: async () => {},
      loadAccepted: async () => {},
    },
    acquisition: {
      data: { connected: false, streaming: false },
      error: null,
      metadata: null,
      pending: false,
      refresh: async () => {},
      connect: stubAction,
      disconnect: stubAction,
      read: stubAction,
      stopRead: stubAction,
      inspect: stubAction,
    },
    runtimeControls: {
      module: () => ({
        status: "Not running",
        parameters: "Uses current parameters",
        active: false,
        available: true,
        connected: false,
        engineLinked: false,
        waitingForEngine: false,
        restartNeeded: false,
        start: { ...stubAction, label: "Start processing" },
        stop: { ...stubAction, label: "Stop processing", reason: "Stopped" },
        read: stubAction,
        stopRead: stubAction,
        notice: null,
        reading: false,
        readingLabel: "Not reading",
        progress: null,
        heading: "Module status",
      }),
      readyFor: () => true,
      matches: () => true,
      currentReason: () => null,
      operationReason: () => null,
    },
    feed: { connection: "open", generation: null, trials: [], acks: [], stimulationStatus: null, error: null },
  };

  const html = renderToStaticMarkup(
    React.createElement(
      I18nProvider,
      null,
      React.createElement(
        ConsoleProvider,
        { value: consoleVal },
        React.createElement(ConfigDrawer, { module: "processing", onClose: () => {} }),
      ),
    ),
  );
  assert.match(html, /role="tablist"/);
  assert.match(html, /Decoder/);
  assert.match(html, /Epoch boundary detector/);
  assert.match(html, /Filters/);
  assert.match(html, /Preset/);
  assert.match(html, /Start processing/);
});

test("useDrawerCatalog settles cleanly without re-fetching when current.set returns a fresh controller", async () => {
  const originalCatalog = pluginConfigApi.catalog;
  const originalProfiles = pluginConfigApi.profiles;
  let catalogCalls = 0;
  pluginConfigApi.catalog = async () => { catalogCalls += 1; return [sampleDef]; };
  pluginConfigApi.profiles = async () => [];

  const english = { language: "en", t: (key, params) => translate("en", key, params) };
  const sameDeps = (a, b) => !!a && !!b && a.length === b.length && a.every((v, i) => Object.is(v, b[i]));
  const hooks = [];
  let entries = {};
  let pending = true;
  let latest;
  let effects = [];

  try {
    for (let round = 0; round < 15; round += 1) {
      if (pending) {
        let cursor = 0;
        pending = false;
        const dispatcher = React.__SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED.ReactCurrentDispatcher;
        const previous = dispatcher.current;
        dispatcher.current = {
          useContext: () => english,
          useState(initial) {
            const i = cursor++;
            hooks[i] ??= { value: typeof initial === "function" ? initial() : initial };
            return [hooks[i].value, (next) => {
              const value = typeof next === "function" ? next(hooks[i].value) : next;
              if (!Object.is(value, hooks[i].value)) { hooks[i].value = value; pending = true; }
            }];
          },
          useRef(initial) { return hooks[cursor++] ??= { current: initial }; },
          useCallback(cb, deps) {
            const i = cursor++;
            if (!sameDeps(hooks[i]?.deps, deps)) hooks[i] = { value: cb, deps };
            return hooks[i].value;
          },
          useEffect(effect, deps) {
            const i = cursor++;
            if (!sameDeps(hooks[i]?.deps, deps)) {
              const prev = hooks[i]; hooks[i] = { deps };
              effects.push(() => { prev?.cleanup?.(); hooks[i].cleanup = effect(); });
            }
          },
        };
        const freshCurrent = {
          entries,
          get: (slot) => entries[slot],
          set: (slot, val) => { entries = { ...entries, [slot]: val }; pending = true; },
        };
        try {
          latest = useDrawerCatalog("acquisition", MODULE_SLOTS.acquisition[0], "acquisition.source", freshCurrent);
        } finally {
          dispatcher.current = previous;
        }
        const queued = effects; effects = [];
        queued.forEach((fn) => fn());
      }
      await Promise.resolve();
      await Promise.resolve();
    }
    assert.equal(pending, false, "useDrawerCatalog must settle instead of looping");
    assert.equal(catalogCalls, 1, "catalog must be fetched once on open");
    assert.equal(latest.localBusy, false, "localBusy must clear after initial load");
  } finally {
    pluginConfigApi.catalog = originalCatalog;
    pluginConfigApi.profiles = originalProfiles;
  }
});
