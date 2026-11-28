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
const { Drawer } = await server.ssrLoadModule("/src/shared/ui/index.tsx");
const { ConfigDrawer } = await server.ssrLoadModule("/src/features/session/ConfigDrawer.tsx");
const { DrawerFilterChain } = await server.ssrLoadModule("/src/features/session/DrawerFilterChain.tsx");
const { DrawerAdvancedSettings } = await server.ssrLoadModule("/src/features/session/DrawerAdvancedSettings.tsx");
const { editorFromProfile, MODULE_SLOTS, useDrawerCatalog } = await server.ssrLoadModule("/src/features/session/useDrawerCatalog.ts");
const { currentBindings, useCurrentConfiguration } = await server.ssrLoadModule("/src/hooks/useCurrentConfiguration.ts");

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
  assert.match(html, /Plugin &amp; standalone controls/);
  assert.match(html, /Start processing/);
  assert.ok(html.indexOf("Preset") < html.indexOf(translate("en", "profiles.currentConfiguration")), "Preset bar renders before parameters");
  assert.ok(html.indexOf(translate("en", "profiles.currentConfiguration")) < html.indexOf("Plugin &amp; standalone controls"), "Parameters render before collapsed controls");
  const pluginLabel = translate("en", "profiles.pluginAndVersion");
  assert.ok(html.includes(pluginLabel), "Plugin selector label renders");
  assert.ok(
    html.indexOf(pluginLabel) < html.indexOf("Plugin &amp; standalone controls"),
    "Without a loaded preset, plugin selector remains visible outside the collapsed controls",
  );

  const loadedPresetHtml = renderToStaticMarkup(
    React.createElement(
      I18nProvider,
      null,
      React.createElement(
        ConsoleProvider,
        {
          value: {
            ...consoleVal,
            current: {
              ...consoleVal.current,
              entries: {
                "processing.decoder": {
                  profile: {
                    format_version: 2,
                    profile_id: "prof-dec",
                    name: "Saved Decoder",
                    kind: "decoder",
                    revision: 1,
                    selection: sampleDef.selection,
                    parameters: {},
                  },
                  selection: sampleDef.selection,
                  plugin: JSON.stringify([sampleDef.selection.package_id, sampleDef.selection.contribution_id, sampleDef.selection.version]),
                  name: "Saved Decoder",
                  parameters: {},
                  processingInput: null,
                },
              },
            },
          },
        },
        React.createElement(ConfigDrawer, { module: "processing", onClose: () => {} }),
      ),
    ),
  );
  assert.ok(loadedPresetHtml.includes(pluginLabel), "Plugin selector still renders inside collapsed controls when preset is loaded");
  assert.ok(
    loadedPresetHtml.indexOf("Plugin &amp; standalone controls") < loadedPresetHtml.indexOf(pluginLabel),
    "With a loaded preset, plugin selector moves inside the collapsed controls section",
  );

  const offlineHtml = renderToStaticMarkup(
    React.createElement(
      I18nProvider,
      null,
      React.createElement(
        ConsoleProvider,
        { value: { ...consoleVal, connected: false } },
        React.createElement(ConfigDrawer, { module: "processing", onClose: () => {} }),
      ),
    ),
  );
  assert.equal(offlineHtml, "", "Disconnected workspace must close the modal drawer so reconnect screens stay interactive");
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

test("opening processing decoder auto-initializes default epoch detector when unset", async () => {
  const originalCatalog = pluginConfigApi.catalog;
  const originalProfiles = pluginConfigApi.profiles;
  const decoderDef = {
    kind: "decoder",
    label: "Classic 40 CCA",
    available: true,
    selection: { package_id: "OmniBCI.classic40_cca", contribution_id: "default", version: "0.1.0" },
    schema: { type: "object", properties: {} },
  };
  const detectorDef = {
    kind: "epoch_detector",
    label: "Default Epoch Detector",
    available: true,
    selection: { package_id: "omnibci.default_epoch_detector", contribution_id: "default", version: "0.1.0" },
    schema: { type: "object", properties: {} },
  };
  pluginConfigApi.catalog = async (kind) => (kind === "epoch_detector" ? [detectorDef] : [decoderDef]);
  pluginConfigApi.profiles = async () => [];

  const english = { language: "en", t: (key, params) => translate("en", key, params) };
  const sameDeps = (a, b) => !!a && !!b && a.length === b.length && a.every((v, i) => Object.is(v, b[i]));
  const hooks = [];
  let entries = {};
  let pending = true;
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
        const controller = {
          entries,
          get: (slot) => entries[slot],
          set: (slot, val) => { entries = { ...entries, [slot]: val }; pending = true; },
        };
        try {
          useDrawerCatalog("processing", MODULE_SLOTS.processing[0], "processing.decoder", controller);
        } finally {
          dispatcher.current = previous;
        }
        const queued = effects; effects = [];
        queued.forEach((fn) => fn());
      }
      await Promise.resolve();
      await Promise.resolve();
    }
    assert.deepEqual(entries["processing.decoder"]?.selection, decoderDef.selection);
    assert.deepEqual(entries["processing.epoch_detector"]?.selection, detectorDef.selection);
  } finally {
    pluginConfigApi.catalog = originalCatalog;
    pluginConfigApi.profiles = originalProfiles;
  }
});

function walkElements(tree) {
  if (Array.isArray(tree)) return tree.flatMap(walkElements);
  return React.isValidElement(tree) ? [tree, ...walkElements(tree.props.children)] : [];
}
function textOf(tree) {
  if (Array.isArray(tree)) return tree.map(textOf).join("");
  if (React.isValidElement(tree)) return textOf(tree.props.children);
  return tree == null || typeof tree === "boolean" ? "" : String(tree);
}
function renderWithI18n(fn) {
  const english = { language: "en", t: (key, params) => translate("en", key, params) };
  const dispatcher = React.__SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED.ReactCurrentDispatcher;
  const previous = dispatcher.current;
  dispatcher.current = { useContext: () => english };
  try { return fn(); }
  finally { dispatcher.current = previous; }
}

test("filter chain supports adding two instances without closing drawer and reordering preserves distinct parameters", () => {
  const filterDef = {
    kind: "filter",
    label: "Bandpass Filter",
    available: true,
    selection: { package_id: "OmniBCI.bandpass", contribution_id: "default", version: "0.1.0" },
    schema: { type: "object", properties: { low_hz: { type: "number" } } },
  };
  let entries = {
    "processing.filters": {
      profile: null,
      selection: filterDef.selection,
      plugin: JSON.stringify(["OmniBCI.bandpass", "default", "0.1.0"]),
      name: "",
      parameters: { low_hz: 4 },
      processingInput: null,
    },
  };
  let filterOrder = [];
  let selectedSlot = null;
  const current = {
    get entries() { return entries; },
    get filterOrder() { return filterOrder; },
    set: (slot, val) => { entries = { ...entries, [slot]: structuredClone(val) }; },
    setFilterOrder: (next) => { filterOrder = [...next]; },
  };
  const renderChain = () => {
    const editorSlot = selectedSlot && filterOrder.includes(selectedSlot) ? selectedSlot : "processing.filters";
    return renderWithI18n(() =>
      DrawerFilterChain({
        editorSlot,
        editor: entries[editorSlot],
        definitions: [filterDef],
        busy: false,
        saveDisabled: false,
        current,
        onSelectFilter: (slot) => { selectedSlot = slot; },
      }),
    );
  };

  // Add first filter instance with low_hz = 4.
  let tree = renderChain();
  assert.match(textOf(tree), /not in the processing chain/);
  walkElements(tree).find((e) => e.type === "button" && textOf(e) === "Add filter instance").props.onClick();
  assert.equal(filterOrder.length, 1);
  assert.equal(selectedSlot, filterOrder[0]);

  // Return to draft via "New filter instance", change parameter to 8, and add second filter.
  tree = renderChain();
  assert.equal(walkElements(tree).some((e) => e.type === "button" && textOf(e) === "Add filter instance"), false);
  walkElements(tree).find((e) => e.type === "button" && textOf(e) === "New filter instance").props.onClick();
  assert.equal(selectedSlot, null);
  entries["processing.filters"] = { ...entries["processing.filters"], parameters: { low_hz: 8 } };
  tree = renderChain();
  walkElements(tree).find((e) => e.type === "button" && textOf(e) === "Add filter instance").props.onClick();
  assert.equal(filterOrder.length, 2);

  // Move second instance above the first and verify submitted bindings order & parameters.
  tree = renderChain();
  const moveUpButtons = walkElements(tree).filter((e) => e.type === "button" && textOf(e) === "Move up");
  assert.equal(moveUpButtons.length, 2);
  assert.equal(moveUpButtons[0].props.disabled, true);
  assert.equal(moveUpButtons[1].props.disabled, false);
  moveUpButtons[1].props.onClick();

  const submitted = currentBindings("processing", entries, filterOrder, null);
  assert.deepEqual(
    submitted.map((b) => b.parameters.low_hz),
    [8, 4],
    "Submitted bindings follow reordered filter chain with each instance's parameters intact",
  );
});

test("advanced drawer preserves empty numeric inputs and validates Actuation timing, port, and baseline duration", async () => {
  const originalModule = pluginConfigApi.module;
  const modConfig = moduleConfiguration();
  pluginConfigApi.module = async (mod) => modConfig.modules[mod];
  const hooks = [];
  let pending = true;
  let effects = [];
  let controller;
  const sameDeps = (a, b) => !!a && !!b && a.length === b.length && a.every((v, i) => Object.is(v, b[i]));
  const settle = async () => {
    for (let round = 0; round < 20; round += 1) {
      if (pending) {
        let cursor = 0;
        pending = false;
        const dispatcher = React.__SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED.ReactCurrentDispatcher;
        const previous = dispatcher.current;
        dispatcher.current = {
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
        try { controller = useCurrentConfiguration(revisionMap(null), {}); }
        finally { dispatcher.current = previous; }
        const queued = effects; effects = [];
        queued.forEach((fn) => fn());
      }
      await Promise.resolve();
    }
  };

  try {
    await settle();
    const runtime = runtimeController({ accepted: revisionMap(null), applied: null });
    const renderAdv = (mod) =>
      renderWithI18n(() =>
        DrawerAdvancedSettings({
          module: mod,
          profile: null,
          busy: false,
          current: controller,
          runtime,
          validationError: controller.validationError(mod),
          onProfileRestored: () => {},
        }),
      );
    const inputByLabel = (tree, label) =>
      walkElements(tree).find((e) => e.type === "input" && e.props["aria-label"] === label);

    // Clearing baseline_duration stores "" and blocks submission; explicit 0 is valid.
    inputByLabel(renderAdv("processing"), "Pre-trigger duration (s)").props.onChange({ target: { value: "" } });
    await settle();
    assert.equal(controller.settings.processing["ALGORITHM.baseline_duration"], "");
    assert.throws(() => controller.request("processing"), /Pre-trigger duration/);
    assert.match(textOf(renderAdv("processing")), /Pre-trigger duration/);
    inputByLabel(renderAdv("processing"), "Pre-trigger duration (s)").props.onChange({ target: { value: "0" } });
    await settle();
    assert.equal(controller.request("processing").settings["ALGORITHM.baseline_duration"], 0);

    // Actuation timing and listen port validation & serialization.
    inputByLabel(renderAdv("actuation"), "Listen port").props.onChange({ target: { value: "" } });
    await settle();
    assert.equal(controller.settings.actuation["ACTUATION.server_port"], "");
    assert.throws(() => controller.request("actuation"), /Listen port/);

    inputByLabel(renderAdv("actuation"), "Listen port").props.onChange({ target: { value: "70000" } });
    await settle();
    assert.throws(() => controller.request("actuation"), /1 and 65535/);

    inputByLabel(renderAdv("actuation"), "Listen port").props.onChange({ target: { value: "8009" } });
    inputByLabel(renderAdv("actuation"), "Watchdog timeout (s)").props.onChange({ target: { value: "" } });
    await settle();
    assert.equal(controller.settings.actuation["ACTUATION.watchdog_timeout_s"], "");
    assert.throws(() => controller.request("actuation"), /Watchdog timeout/);

    inputByLabel(renderAdv("actuation"), "Watchdog timeout (s)").props.onChange({ target: { value: "0" } });
    await settle();
    assert.throws(() => controller.request("actuation"), /Watchdog timeout must be a positive/);

    inputByLabel(renderAdv("actuation"), "Watchdog timeout (s)").props.onChange({ target: { value: "2.5" } });
    inputByLabel(renderAdv("actuation"), "Maximum command age (s)").props.onChange({ target: { value: "-0.1" } });
    await settle();
    assert.throws(() => controller.request("actuation"), /Maximum command age/);

    inputByLabel(renderAdv("actuation"), "Maximum command age (s)").props.onChange({ target: { value: "0" } });
    await settle();
    const req = controller.request("actuation");
    assert.equal(req.settings["ACTUATION.server_port"], 8009);
    assert.equal(req.settings["ACTUATION.watchdog_timeout_s"], 2.5);
    assert.equal(req.settings["ACTUATION.max_command_age_s"], 0);
  } finally {
    pluginConfigApi.module = originalModule;
  }
});

test("ConfigDrawer surfaces conflict recovery, schema errors, single mapping alert, and reconnect source_revision", () => {
  const modConfig = moduleConfiguration();
  const runtime = runtimeController({
    status: {
      running: false,
      accepted: { acquisition: "acq-a", processing: "proc-a", stimulation: null, actuation: null, engine: null },
      applied: { acquisition: "acq-b", processing: "proc-b", stimulation: null, actuation: null, engine: null },
      operations: {},
      recovery: {},
      errors: {},
    },
  });
  const stubAction = { pending: false, error: null, label: "Start", reason: null, run: async () => {} };
  const loadedModules = [];
  const decoderSel = { package_id: "example.dec", contribution_id: "main", version: "1.0.0" };
  const decoderKey = JSON.stringify(["example.dec", "main", "1.0.0"]);
  const consoleVal = {
    connected: true,
    engine: { data: { running: false }, error: null, refresh: async () => {} },
    runtime,
    current: {
      entries: {
        "processing.decoder": {
          profile: null,
          selection: decoderSel,
          schema: { type: "object", properties: { window_s: { type: "number", minimum: 1 } } },
          available: true,
          plugin: decoderKey,
          name: "",
          parameters: { window_s: 0 },
          processingInput: {
            schema_version: 2,
            outputs: [
              { name: "C3", source_channel_id: "ch-1" },
              { name: "C3", source_channel_id: "ch-2" },
            ],
          },
        },
      },
      filterOrder: [],
      settings: {},
      modules: Object.fromEntries(
        ["acquisition", "processing", "stimulation", "actuation"].map((m) => [
          m,
          { activation: modConfig.modules[m], ready: true, error: null, conflicted: m === "processing" },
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
      loadAccepted: async (m) => { loadedModules.push(m); },
    },
    acquisition: {
      data: { connected: false, streaming: false }, error: null, metadata: null, pending: false,
      refresh: async () => {}, connect: stubAction, disconnect: stubAction, read: stubAction, stopRead: stubAction, inspect: stubAction,
    },
    runtimeControls: {
      signal: { data: { source_revision: "src-rev-42" }, error: null, refresh: async () => {} },
      module: () => ({
        status: "Not running", parameters: "Uses current parameters", active: false, available: true,
        connected: false, engineLinked: false, waitingForEngine: false, restartNeeded: false,
        start: { ...stubAction, label: "Start processing" }, stop: { ...stubAction, label: "Stop processing", reason: "Stopped" },
        read: stubAction, stopRead: stubAction, notice: null, reading: false, readingLabel: "Not reading", progress: null, heading: "Module status",
      }),
      readyFor: () => true, matches: () => true, currentReason: () => null, operationReason: () => null,
    },
    feed: { connection: "open", generation: null, trials: [], acks: [], stimulationStatus: null, error: null },
  };

  const html = renderToStaticMarkup(
    React.createElement(
      I18nProvider,
      null,
      React.createElement(ConsoleProvider, { value: consoleVal }, React.createElement(ConfigDrawer, { module: "processing", onClose: () => {} })),
    ),
  );
  // Multi-client conflict banner & Load accepted button present.
  assert.match(html, /Load accepted configuration/);
  // Duplicate channel name produces exactly ONE alert (from ProcessingInput, not duplicated by ConfigDrawer).
  const mappingAlerts = html.match(/Algorithm channel names must be unique\./g) ?? [];
  assert.equal(mappingAlerts.length, 1);

  // Verify ProcessingInput receives combined acquisition + processing + source_revision key, and schema errors render when definition loaded.
  const hooks = [];
  let cursor = 0;
  let ctxCall = 0;
  const english = { language: "en", t: (key, params) => translate("en", key, params) };
  const dispatcher = React.__SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED.ReactCurrentDispatcher;
  const previous = dispatcher.current;
  dispatcher.current = {
    useContext: () => (++ctxCall === 2 ? consoleVal : english),
    useId: () => `id-${cursor++}`,
    useState(initial) {
      const i = cursor++;
      if (i === 3) return [[{ kind: "decoder", label: "Example Decoder", available: true, selection: decoderSel, schema: { type: "object", properties: { window_s: { type: "number", minimum: 1 } } } }], () => {}];
      hooks[i] ??= { value: typeof initial === "function" ? initial() : initial };
      return [hooks[i].value, () => {}];
    },
    useRef: (initial) => ({ current: initial }),
    useCallback: (cb) => cb,
    useEffect: () => {},
  };
  let tree;
  try { tree = ConfigDrawer({ module: "processing", onClose: () => {} }); }
  finally { dispatcher.current = previous; }

  const all = walkElements(tree);
  const loadBtn = all.find((e) => e.type === "button" && textOf(e) === "Load accepted configuration");
  assert.ok(loadBtn);
  loadBtn.props.onClick();
  assert.deepEqual(loadedModules, ["processing"]);

  const schemaErrorList = all.find((e) => e.type === "ul" && e.props.className === "schema-errors");
  assert.ok(schemaErrorList, "Schema error list renders beside editor");
  assert.match(textOf(schemaErrorList), /minimum is 1/);

  const presetBar = all.find((e) => e.type?.name === "PresetBar");
  assert.equal(presetBar.props.saveDisabled, true, "Invalid plugin schema disables Save");

  const procInput = all.find((e) => e.type?.name === "ProcessingInput");
  assert.equal(procInput.props.configurationRevision, "acq-a:acq-b:proc-a:proc-b:src-rev-42");
});

test("ConfigDrawer exposes Retry loading configuration when module configuration loading fails", () => {
  const modConfig = moduleConfiguration();
  const runtime = runtimeController({
    status: { running: false, accepted: revisionMap(null), applied: null, operations: {}, recovery: {}, errors: {} },
  });
  const stubAction = { pending: false, error: null, label: "Start", reason: null, run: async () => {} };
  const reloaded = [];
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
          { activation: modConfig.modules[m], ready: m !== "acquisition", error: m === "acquisition" ? "Network timeout" : null, conflicted: false },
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
      reload: async (m) => { reloaded.push(m); },
      loadAccepted: async () => {},
    },
    acquisition: {
      data: { connected: false, streaming: false }, error: null, metadata: null, pending: false,
      refresh: async () => {}, connect: stubAction, disconnect: stubAction, read: stubAction, stopRead: stubAction, inspect: stubAction,
    },
    runtimeControls: {
      signal: { data: null, error: null, refresh: async () => {} },
      module: () => ({
        status: "Not running", parameters: "", active: false, available: true,
        connected: false, engineLinked: false, waitingForEngine: false, restartNeeded: false,
        start: stubAction, stop: stubAction, read: stubAction, stopRead: stubAction, notice: null,
        reading: false, readingLabel: "Not reading", progress: null, heading: "Module status",
      }),
      readyFor: () => false, matches: () => false, currentReason: () => "Network timeout", operationReason: () => null,
    },
    feed: { connection: "open", generation: null, trials: [], acks: [], stimulationStatus: null, error: null },
  };

  let cursor = 0;
  let ctxCall = 0;
  const hooks = [];
  const english = { language: "en", t: (key, params) => translate("en", key, params) };
  const dispatcher = React.__SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED.ReactCurrentDispatcher;
  const previous = dispatcher.current;
  dispatcher.current = {
    useContext: () => (++ctxCall === 2 ? consoleVal : english),
    useId: () => `id-${cursor++}`,
    useState(initial) {
      const i = cursor++;
      hooks[i] ??= { value: typeof initial === "function" ? initial() : initial };
      return [hooks[i].value, () => {}];
    },
    useRef: (initial) => ({ current: initial }),
    useCallback: (cb) => cb,
    useEffect: () => {},
  };
  let tree;
  try { tree = ConfigDrawer({ module: "acquisition", onClose: () => {} }); }
  finally { dispatcher.current = previous; }

  const all = walkElements(tree);
  assert.match(textOf(tree), /Network timeout/);
  const retryBtn = all.find((e) => e.type === "button" && textOf(e) === "Retry loading configuration");
  assert.ok(retryBtn, "Retry loading configuration button must render on module load error");
  assert.equal(retryBtn.props.disabled, false);
  retryBtn.props.onClick();
  assert.deepEqual(reloaded, ["acquisition"]);
});

test("Drawer opens as a non-modal side panel, handles Escape while respecting modal dialogs, and restores focus cleanly", () => {
  const originalDocument = globalThis.document;
  try {
    for (const mode of ["opener", "fallback", "background-clicked"]) {
      const events = [];
      const opener = { isConnected: mode === "opener", focus: () => events.push("focus-opener") };
      const fallback = { isConnected: true, focus: () => events.push("focus-fallback") };
      const backgroundControl = { isConnected: true, focus: () => events.push("focus-bg") };
      const closeBtn = { focus: () => events.push("focus-close") };
      const dialogNode = {
        open: false,
        contains: (el) => el === closeBtn,
        show() { this.open = true; events.push("show"); },
        close() { this.open = false; events.push("close"); },
      };
      const listeners = new Map();
      let hasModalChild = false;
      globalThis.document = {
        body: {},
        activeElement: mode === "opener" ? opener : null,
        querySelector: (sel) => {
          if (sel === "dialog:modal") return hasModalChild ? {} : null;
          if (sel === "#pipeline-node-acquisition .node-card-trigger") return fallback;
          return null;
        },
        addEventListener: (name, fn) => listeners.set(name, fn),
        removeEventListener: (name, fn) => { if (listeners.get(name) === fn) listeners.delete(name); },
      };
      let closedCount = 0;
      const hooks = [];
      let cursor = 0;
      let cleanups = [];
      const dispatcher = React.__SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED.ReactCurrentDispatcher;
      const previous = dispatcher.current;
      dispatcher.current = {
        useId: () => `drawer-${cursor++}`,
        useRef: (initial) => (hooks[cursor++] ??= { current: initial }),
        useEffect(effect) { cleanups.push(effect); },
      };
      let tree;
      try {
        tree = Drawer({
          open: true,
          title: "Acquisition",
          subtitle: "Source",
          closeLabel: "Close",
          returnFocusSelector: "#pipeline-node-acquisition .node-card-trigger",
          onClose: () => { closedCount += 1; },
          children: React.createElement("p", null, "Body"),
        });
      } finally {
        dispatcher.current = previous;
      }

      assert.equal(tree.type, "dialog");
      assert.equal(tree.props.className, "ui-drawer");
      const closeEl = walkElements(tree).find((e) => e.type === "button" && e.props["aria-label"] === "Close");
      assert.ok(closeEl);
      tree.ref.current = dialogNode;
      closeEl.ref.current = closeBtn;

      const teardown = cleanups.map((fn) => fn()).filter(Boolean);
      assert.deepEqual(events, ["show", "focus-close"]);
      globalThis.document.activeElement = mode === "background-clicked" ? backgroundControl : closeBtn;

      // Escape while a nested modal ConfigDialog is open must NOT close the drawer.
      hasModalChild = true;
      let modalEscPrevented = false;
      listeners.get("keydown")({ key: "Escape", defaultPrevented: false, preventDefault() { modalEscPrevented = true; } });
      assert.equal(modalEscPrevented, false);
      assert.equal(closedCount, 0);

      // Escape with no modal dialog open closes the non-modal drawer.
      hasModalChild = false;
      let escPrevented = false;
      listeners.get("keydown")({ key: "Escape", defaultPrevented: false, preventDefault() { escPrevented = true; } });
      assert.equal(escPrevented, true);
      assert.equal(closedCount, 1);

      // Unmount closes the drawer and restores focus only if user did not move focus to background.
      teardown.forEach((fn) => fn());
      assert.equal(listeners.has("keydown"), false);
      assert.deepEqual(events, [
        "show",
        "focus-close",
        "close",
        ...(mode === "opener" ? ["focus-opener"] : mode === "fallback" ? ["focus-fallback"] : []),
      ]);
    }
  } finally {
    globalThis.document = originalDocument;
  }
});
