/** Current plugin values survive workspace & drawer navigation; transient settings retain discard protection. */
import assert from "node:assert/strict";
import { moduleConfiguration, revisionMap } from "./module-fixtures.mjs";
import { after, test } from "node:test";
import React from "react";
import { createServer } from "vite";

const server = await createServer({ server: { middlewareMode: true, hmr: false, ws: false, watch: null } });
after(() => server.close());
const { default: App } = await server.ssrLoadModule("/src/App.tsx");
const { ConfigDialog } = await server.ssrLoadModule("/src/shared/ui/ConfigDialog.tsx");
const { translate } = await server.ssrLoadModule("/src/i18n.tsx");
const { api } = await server.ssrLoadModule("/src/api/client.ts");
const { pluginConfigApi } = await server.ssrLoadModule("/src/api/plugin-config.ts");
const { runtimeConfigApi } = await server.ssrLoadModule("/src/api/runtime-config.ts");
const desktop = await server.ssrLoadModule("/src/platform/index.tsx");
const english = { language: "en", t: (key, params) => translate("en", key, params) };
const sameDependencies = (a, b) => !!a && !!b && a.length === b.length && a.every((value, i) => Object.is(value, b[i]));

function harness(Component, props = {}, attachRefs = () => {}) {
  const hooks = [];
  let cursor = 0, pending = true, tree, effects = [];
  const dispatcher = {
    useContext: () => english,
    useId() { return `test-${cursor++}`; },
    useState(initial) {
      const i = cursor++;
      hooks[i] ??= { value: typeof initial === "function" ? initial() : initial };
      return [hooks[i].value, (next) => {
        const value = typeof next === "function" ? next(hooks[i].value) : next;
        if (!Object.is(value, hooks[i].value)) { hooks[i].value = value; pending = true; }
      }];
    },
    useRef(initial) { return hooks[cursor++] ??= { current: initial }; },
    useCallback(callback, deps) {
      const i = cursor++;
      if (!sameDependencies(hooks[i]?.deps, deps)) hooks[i] = { value: callback, deps };
      return hooks[i].value;
    },
    useEffect(effect, deps) {
      const i = cursor++;
      if (!sameDependencies(hooks[i]?.deps, deps)) {
        const previous = hooks[i]; hooks[i] = { deps };
        effects.push(() => { previous?.cleanup?.(); hooks[i].cleanup = effect(); });
      }
    },
  };
  return {
    get tree() { return tree; },
    updateProps(next) { Object.assign(props, next); pending = true; },
    async settle() {
      for (let round = 0; round < 40; round += 1) {
        if (pending) {
          const current = React.__SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED.ReactCurrentDispatcher;
          const previous = current.current;
          cursor = 0; pending = false; current.current = dispatcher;
          try { tree = Component(props); } finally { current.current = previous; }
          attachRefs(tree);
          const queued = effects; effects = []; queued.forEach((effect) => effect());
        }
        await Promise.resolve();
      }
      assert.equal(pending, false, "Navigation component did not settle");
    },
    dispose() { hooks.forEach((hook) => hook?.cleanup?.()); },
  };
}

function elements(tree) {
  if (Array.isArray(tree)) return tree.flatMap(elements);
  return React.isValidElement(tree) ? [tree, ...elements(tree.props.children)] : [];
}
const component = (h, name) => elements(h.tree).find((item) => item.type.name === name);
const workbench = (h) => elements(h.tree).find((item) => item.props?.className === "workbench");
const consoleCtx = (h) => component(h, "ConsoleProvider").props.value;
const navigation = (h, label) => {
  const rail = component(h, "ActivityRail");
  if (rail) {
    const dispatcher = React.__SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED.ReactCurrentDispatcher;
    const previous = dispatcher.current;
    dispatcher.current = { useContext: () => english };
    try {
      const rendered = rail.type(rail.props);
      return elements(rendered).find((item) => item.type === "button" && item.props["aria-label"] === label);
    } finally {
      dispatcher.current = previous;
    }
  }
  return elements(h.tree).find((item) => item.type === "button" && item.props["aria-label"] === label);
};

async function withApp(action, { desktopMode = false, applying = false, connected = true, keepRuntimeSnapshot = false } = {}) {
  const original = Object.fromEntries(["window", "document", "location", "localStorage", "WebSocket", "fetch"].map((key) => [key, globalThis[key]]));
  const originalStatus = runtimeConfigApi.status;
  const originalSnapshot = api.runtimeSnapshot;
  const originalModule = pluginConfigApi.module;
  pluginConfigApi.module = async (module) => moduleConfiguration().modules[module];
  const listeners = new Map(), editorStates = [], resultSubscriptions = [], resultListeners = [];
  const location = { hash: "#acquisition", protocol: "http:", host: "localhost" };
  const localStorage = { getItem: () => null, setItem: () => {} };
  const state = { running: false, accepted: revisionMap(null), applied: null, generation: null, recovery: {},
    operations: applying ? { acquisition: { module: "acquisition", affected_modules: ["acquisition"], operation_id: "operation-1", status: "applying", stage: "rebuilding" } } : {} };
  let snapshotRevision = 0;
  globalThis.window = { location, localStorage, history: { replaceState: (_state, _title, hash) => { location.hash = hash; } },
    addEventListener: (event, listener) => listeners.set(event, listener),
    removeEventListener: (event, listener) => { if (listeners.get(event) === listener) listeners.delete(event); } };
  globalThis.location = location; globalThis.localStorage = localStorage;
  globalThis.document = { hidden: true, documentElement: { style: {} } };
  globalThis.WebSocket = class { close() {} };
  globalThis.fetch = () => new Promise(() => {});
  runtimeConfigApi.status = async () => structuredClone(state);
  if (!keepRuntimeSnapshot) {
    api.runtimeSnapshot = async () => ({
      instance_id: "test-inst",
      revision: ++snapshotRevision,
      engine: { running: state.running, acquisition_alive: false, processor_alive: false, stimulation_connected: false, actuation_connected: false },
      acquisition: { connected: false, streaming: false, source: null, sample_rate: null, channel_count: null, metadata_available: false, metadata_provenance: null, connection_id: null },
      stimulation: { active: false, process_alive: false, connected: false, engine_linked: false, engine_connected: false, paradigm: null },
      actuation: { active: false, process_alive: false, connected: false, engine_linked: false, engine_connected: false, effector: null, last_fault: null, last_state: null },
      runtime: structuredClone(state),
      signal: null,
    });
  }
  if (desktopMode) {
    desktop.setDesktopConnection({ id: "server", kind: "owned", status: "ready" });
    window.omnibciDesktop = {
      subscribeResults: (id, listener) => {
        resultSubscriptions.push(id);
        if (listener) resultListeners.push(listener);
        return () => {};
      },
      setEditorState: (value) => editorStates.push(value),
    };
  }
  const focusEvents = [];
  const heading = { setAttribute: (name, value) => { heading[name] = value; }, focus: () => focusEvents.push(location.hash) };
  const content = { querySelector: () => heading, focus: () => focusEvents.push("main") };
  const h = harness(App, { connected }, (tree) => { elements(tree).find((item) => item.type === "main").ref.current = content; });
  try { await h.settle(); await action({ h, listeners, editorStates, state, focusEvents, heading, resultSubscriptions, resultListeners }); }
  finally { h.dispose(); runtimeConfigApi.status = originalStatus; api.runtimeSnapshot = originalSnapshot; pluginConfigApi.module = originalModule; Object.assign(globalThis, original); }
}

const currentSource = {
  profile: null, selection: { package_id: "example.source", contribution_id: "main", version: "1.0.0" },
  plugin: '["example.source","main","1.0.0"]', name: "", parameters: { address: "new-device" }, processingInput: null,
};

for (const trigger of ["workspace", "hash", "shortcut"]) {
  test(`${trigger} navigation preserves current values without requiring a profile save`, async () => {
    await withApp(async ({ h, listeners }) => {
      consoleCtx(h).current.set("acquisition.source", currentSource);
      await h.settle();
      if (trigger === "workspace") navigation(h, "Results").props.onClick();
      else if (trigger === "hash") { window.location.hash = "#run"; listeners.get("hashchange")(); }
      else workbench(h).props.onKeyDown({ ctrlKey: true, key: ",", target: {}, preventDefault() {} });
      await h.settle();
      assert.equal(component(h, "ConfigDialog"), undefined);
      assert.equal(window.location.hash, trigger === "shortcut" ? "#general" : trigger === "workspace" ? "#results" : "#session");
      assert.ok(listeners.has("beforeunload"), "Leaving the app still protects unapplied values");
      window.location.hash = "#acquisition"; listeners.get("hashchange")(); await h.settle();
      assert.deepEqual(consoleCtx(h).current.entries["acquisition.source"], currentSource);
    });
  });
}

test("host settings still require an explicit discard before navigation", async () => {
  await withApp(async ({ h }) => {
    workbench(h).props.onKeyDown({ ctrlKey: true, key: ",", target: {}, preventDefault() {} }); await h.settle();
    component(h, "ConfigCard").props.onDirtyChange(true); await h.settle();
    navigation(h, "Session").props.onClick(); await h.settle();
    assert.equal(window.location.hash, "#general");
    component(h, "ConfigDialog").props.onCancel(); await h.settle();
    assert.ok(component(h, "ConfigCard"));
    navigation(h, "Session").props.onClick(); await h.settle();
    component(h, "ConfigDialog").props.onConfirm(); await h.settle();
    assert.equal(window.location.hash, "#session");
  });
});

test("legacy setup and run hashes map cleanly into Session drawer and board states", async () => {
  await withApp(async ({ h, listeners }) => {
    assert.equal(component(h, "SessionPage").props.activeDrawer, "acquisition");
    window.location.hash = "#run"; listeners.get("hashchange")(); await h.settle();
    assert.equal(window.location.hash, "#session");
    assert.equal(component(h, "SessionPage").props.activeDrawer, null);
    window.location.hash = "#processing"; listeners.get("hashchange")(); await h.settle();
    assert.equal(window.location.hash, "#processing");
    assert.equal(component(h, "SessionPage").props.activeDrawer, "processing");
    assert.equal(component(h, "ConfigDialog"), undefined);
  });
});

test("Skip to editor focuses the page heading without changing the hash route or draft", async () => {
  await withApp(async ({ h, focusEvents, heading }) => {
    assert.deepEqual(focusEvents, [], "Initial loading does not steal focus");
    consoleCtx(h).current.set("acquisition.source", currentSource); await h.settle();
    const skip = elements(h.tree).find((item) => item.type === "a" && item.props.className === "skip-link");
    let prevented = false;
    skip.props.onClick({ preventDefault() { prevented = true; } });
    assert.equal(prevented, true);
    assert.equal(heading.tabindex, "-1");
    assert.deepEqual(focusEvents, ["#acquisition"]);
    assert.equal(window.location.hash, "#acquisition");
    assert.equal(component(h, "ConfigDialog"), undefined);
  });
});

test("navigation focuses the new page while preserving current configuration", async () => {
  await withApp(async ({ h, focusEvents }) => {
    consoleCtx(h).current.set("acquisition.source", currentSource);
    await h.settle();
    navigation(h, "Results").props.onClick(); await h.settle();
    assert.deepEqual(focusEvents, ["#results"]);
    assert.deepEqual(consoleCtx(h).current.entries["acquisition.source"], currentSource);
    await component(h, "RuntimeConfigurationReview").props.runtime.refresh(); await h.settle();
    assert.deepEqual(focusEvents, ["#results"], "Background status polling does not move focus");
  });
});

test("settings shortcuts ignore handled events and keys inside dialogs", async () => {
  await withApp(async ({ h, focusEvents }) => {
    for (const event of [{ defaultPrevented: true, target: {} }, { target: { closest: () => ({}) } }]) {
      workbench(h).props.onKeyDown({ ctrlKey: true, key: ",", preventDefault() { assert.fail("Dialog shortcut was intercepted"); }, ...event });
      await h.settle();
      assert.equal(window.location.hash, "#acquisition");
    }
    assert.deepEqual(focusEvents, []);
  });
});

test("drawer open and close transitions preserve current values without stealing focus to the page heading", async () => {
  await withApp(async ({ h, focusEvents }) => {
    consoleCtx(h).current.set("acquisition.source", currentSource);
    await h.settle();
    component(h, "SessionPage").props.onCloseDrawer(); await h.settle();
    assert.equal(window.location.hash, "#session");
    assert.deepEqual(consoleCtx(h).current.entries["acquisition.source"], currentSource);
    assert.deepEqual(focusEvents, [], "Closing the drawer must not steal focus to the page heading");
    component(h, "SessionPage").props.onOpenModule("processing"); await h.settle();
    assert.equal(window.location.hash, "#processing");
    assert.equal(component(h, "SessionPage").props.activeDrawer, "processing");
    assert.deepEqual(focusEvents, [], "Opening a drawer must not steal focus to the page heading");
  });
});

test("browser refresh stays protected until an in-flight runtime application settles", async () => {
  await withApp(async ({ h, listeners, state }) => {
    const event = { prevented: false, preventDefault() { this.prevented = true; } };
    assert.ok(listeners.has("beforeunload"));
    listeners.get("beforeunload")(event);
    assert.equal(event.prevented, true); assert.equal(event.returnValue, "");
    state.operations.acquisition = { module: "acquisition", affected_modules: ["acquisition"], operation_id: "operation-1", status: "succeeded", stage: "complete" };
    await component(h, "RuntimeConfigurationReview").props.runtime.refresh(); await h.settle();
    assert.equal(listeners.has("beforeunload"), false);
  }, { applying: true });
});

test("desktop delegates dirty protection to its existing native connection and close guard", async () => {
  await withApp(async ({ h, listeners, editorStates }) => {
    consoleCtx(h).current.set("acquisition.source", currentSource); await h.settle();
    assert.deepEqual(editorStates.at(-1), { dirty: true });
    assert.equal(listeners.has("beforeunload"), false);
  }, { desktopMode: true, applying: true });
});

test("discard dialogs describe the consequence and focus Keep editing; Escape preserves edits", async () => {
  let cancelled = 0, confirmed = 0;
  const h = harness(ConfigDialog, { title: "Unsaved changes", message: "Discard the draft?", confirmLabel: "Discard changes",
    cancelLabel: "Keep editing", onCancel: () => { cancelled += 1; }, onConfirm: () => { confirmed += 1; } });
  await h.settle();
  const dialog = h.tree;
  const description = elements(h.tree).find((item) => item.type === "p");
  assert.equal(dialog.props["aria-describedby"], description.props.id);
  const cancel = elements(h.tree).find((item) => item.type === "button" && item.props.type === "button");
  assert.equal(cancel.props.children, "Keep editing"); assert.equal(cancel.props.autoFocus, true);
  let prevented = false, stopped = false;
  dialog.props.onCancel({ preventDefault() { prevented = true; }, stopPropagation() { stopped = true; } });
  assert.equal(prevented, true); assert.equal(stopped, true); assert.equal(cancelled, 1); assert.equal(confirmed, 0);
  h.dispose();
});

test("closing a dialog restores focus only while the original control still exists", async () => {
  const originalDocument = globalThis.document;
  try {
    for (const connected of [true, false]) {
      let focused = 0, closed = 0;
      const opener = { isConnected: connected, focus: () => { focused += 1; } };
      globalThis.document = { activeElement: opener };
      const h = harness(ConfigDialog, { title: "Discard draft", message: "Pending edits will be lost.", confirmLabel: "Discard",
        onConfirm() {}, onCancel() {} }, (tree) => {
        tree.ref.current = { showModal() { document.activeElement = {}; }, close() { closed += 1; } };
      });
      await h.settle(); h.dispose();
      assert.equal(closed, 1);
      assert.equal(focused, connected ? 1 : 0);
    }
  } finally { globalThis.document = originalDocument; }
});

const currentRequest = () => ({ settings: {}, expected_revision: "rev-1", bindings: [{
  slot: "acquisition.source", selection: currentSource.selection, parameters: {},
}] });

async function withSharedAcquisition(action, options = {}) {
  const original = { ...api }, originalRuntime = { ...runtimeConfigApi };
  const source = { connected: false, streaming: false, connection_id: null }, calls = [];
  const server = { status: async () => ({ ...source }) };
  let engineState;
  let snapshotRevision = 0;
  api.engineStatus = async () => ({ running: engineState?.running ?? false });
  api.acquisitionStatus = () => server.status();
  api.runtimeSnapshot = async () => {
    const rev = ++snapshotRevision;
    const acq = await server.status();
    return {
      instance_id: "test-inst",
      revision: rev,
      engine: { running: engineState?.running ?? false, acquisition_alive: false, processor_alive: false, stimulation_connected: false, actuation_connected: false },
      acquisition: acq,
      stimulation: { active: false, process_alive: false, connected: false, engine_linked: false, engine_connected: false, paradigm: null },
      actuation: { active: false, process_alive: false, connected: false, engine_linked: false, engine_connected: false, effector: null, last_fault: null, last_state: null },
      runtime: engineState ? structuredClone(engineState) : null,
      signal: null,
    };
  };
  try {
    await withApp(async ({ h, state, listeners, resultListeners }) => {
      engineState = state;
      Object.assign(state, { running: true, generation: "engine-1", accepted: revisionMap("rev-1"), applied: revisionMap("rev-1") });
      pluginConfigApi.module = async (module) => moduleConfiguration({ revision: "rev-1", bindings: [{ slot: "acquisition.source",
        kind: "acquisition", selection: currentSource.selection, parameters: {} }] }).modules[module];
      runtimeConfigApi.operation = async () => {
        if (!state.operations.acquisition) throw new Error("Operation is not yet visible");
        return state.operations.acquisition;
      };
      api.acqConnect = async ({ operation_id }) => {
        calls.push("connect"); Object.assign(source, { connected: true, connection_id: "source-1" });
        state.operations.acquisition = { operation_id, module: "acquisition", affected_modules: ["acquisition"],
          status: "succeeded", target_revisions: { acquisition: "rev-1" }, result: { configuration_applied: true, action: "connected" } };
        return state.operations.acquisition;
      };
      api.acqDisconnect = async () => { calls.push("disconnect"); Object.assign(source, { connected: false, connection_id: null }); };
      api.acqMetadata = async () => assert.fail("Connect must not inspect metadata");
      api.acqStreamStart = async () => { calls.push("read"); source.streaming = true; };
      api.acqStreamStop = async () => { calls.push("stop"); source.streaming = false; };
      const controller = () => consoleCtx(h).acquisition;
      await controller().refresh(); await h.settle();
      await action({ h, source, calls, controller, server, state, listeners, resultListeners });
    }, { keepRuntimeSnapshot: true, ...options });
  } finally { Object.assign(api, original); Object.assign(runtimeConfigApi, originalRuntime); }
}

test("Session and Results share connection state through connect, reading, stop and disconnect", async () => {
  await withSharedAcquisition(async ({ h, calls, controller }) => {
    await controller().connect.run(currentRequest()); await h.settle();
    assert.equal(controller().data.connected, true);
    assert.deepEqual(calls, ["connect"]);
    component(h, "SessionPage").props.onResults(); await h.settle();
    assert.ok(component(h, "ResultsPage"));
    assert.equal(controller().data.connected, true);
    await controller().read.run({ expected_revision: "rev-1", generation: "engine-1", connection_id: "source-1" }); await h.settle();
    assert.equal(controller().data.streaming, true);
    await controller().stopRead.run(); await h.settle();
    assert.equal(controller().data.connected, true);
    assert.equal(controller().data.streaming, false);
    await controller().disconnect.run(); await h.settle();
    component(h, "ResultsPage").props.onOpenSession(); await h.settle();
    assert.ok(component(h, "SessionPage"));
    assert.equal(controller().data.connected, false);
    assert.deepEqual(calls, ["connect", "read", "stop", "disconnect"]);
  });
});

test("a pending shared connection survives navigation and blocks duplicate commands", async () => {
  await withSharedAcquisition(async ({ h, calls, controller }) => {
    let finish;
    const connect = api.acqConnect;
    api.acqConnect = async (body) => { await new Promise((resolve) => { finish = resolve; }); return connect(body); };
    const connecting = controller().connect.run(currentRequest());
    await h.settle();
    assert.equal(controller().pending, true);
    navigation(h, "Results").props.onClick(); await h.settle();
    assert.ok(component(h, "ResultsPage"));
    await controller().connect.run(currentRequest());
    finish(); await connecting; await h.settle();
    assert.equal(controller().pending, false);
    assert.deepEqual(calls, ["connect"]);
  });
});

test("a failed connection refreshes actual status and keeps its error when switching pages", async () => {
  await withSharedAcquisition(async ({ h, source, controller, server }) => {
    api.acqConnect = async () => { Object.assign(source, { connected: true, connection_id: "source-1" }); throw new Error("Reply timed out"); };
    await controller().connect.run(currentRequest()); await h.settle();
    assert.equal(controller().data.connected, true);
    assert.match(controller().connect.error, /Reply timed out/);
    navigation(h, "Results").props.onClick(); await h.settle();
    assert.equal(controller().data.connected, true);
    assert.match(controller().connect.error, /Reply timed out/);
    server.status = async () => { throw new Error("Status unavailable"); };
    await controller().refresh(); await h.settle();
    assert.match(controller().error.message, /Status unavailable/);
    navigation(h, "Session").props.onClick(); await h.settle();
    assert.match(controller().error.message, /Status unavailable/);
  });
});

for (const staleFailure of [false, true]) test(`older acquisition status cannot overwrite a newer refresh (failure=${staleFailure})`, async () => {
  await withSharedAcquisition(async ({ h, controller, server }) => {
    let resolveOld, rejectOld;
    server.status = () => new Promise((resolve, reject) => { resolveOld = resolve; rejectOld = reject; });
    const older = controller().refresh();
    server.status = async () => ({ connected: true, streaming: false, connection_id: "current" });
    await controller().refresh(); await h.settle();
    if (staleFailure) rejectOld(new Error("Old status failure"));
    else resolveOld({ connected: false, streaming: false, connection_id: null });
    await older; await h.settle();
    assert.equal(controller().data.connection_id, "current");
    assert.equal(controller().error, null);
  });
});

for (const unavailable of [false, true]) test(`Disconnect rejects a changed or unavailable source (unavailable=${unavailable})`, async () => {
  await withSharedAcquisition(async ({ h, source, calls, controller, server }) => {
    await controller().connect.run(currentRequest()); await h.settle();
    if (unavailable) server.status = async () => null;
    else source.connection_id = "replacement";
    await controller().disconnect.run(); await h.settle();
    assert.deepEqual(calls, ["connect"]);
    assert.match(controller().disconnect.error, unavailable ? /status is unavailable/ : /connection changed/);
  });
});

test("Disconnect rejects instead of acting on stale cached connection when WebSocket reconnects during status check", async () => {
  await withSharedAcquisition(async ({ h, source, calls, controller, server, resultListeners }) => {
    api.results = async () => ({ generation: "engine-1", trials: [] });
    await controller().connect.run(currentRequest()); await h.settle();
    assert.equal(controller().data.connection_id, "source-1");
    const heldCheck = Promise.withResolvers();
    let checkStarted = false;
    server.status = () => {
      if (!checkStarted) {
        checkStarted = true;
        return heldCheck.promise;
      }
      return Promise.resolve({ connected: true, streaming: false, connection_id: "source-2" });
    };
    const disconnecting = controller().disconnect.run();
    await h.settle();
    assert.equal(checkStarted, true);
    // Fire a real results-socket open event to advance the snapshot epoch while Disconnect's GET is in flight.
    source.connection_id = "source-2";
    resultListeners.at(-1)({ type: "open" });
    heldCheck.resolve({ connected: true, streaming: false, connection_id: "source-2" });
    await disconnecting;
    await h.settle();
    assert.deepEqual(calls, ["connect"], "Disconnect must not be sent against the replacement connection");
    assert.match(controller().disconnect.error, /status is unavailable/);
  }, { desktopMode: true });
});

test("module stop ownership survives navigation and rejects duplicate Stop", async () => {
  const { signalConfigApi } = await server.ssrLoadModule("/src/api/signal-config.ts");
  const originalSignal = signalConfigApi.get;
  try {
    signalConfigApi.get = async () => null;
    await withSharedAcquisition(async ({ h }) => {
      api.stimulationStatus = async () => ({ active: false, process_alive: false, connected: false, paradigm: null });
      api.actuationStatus = async () => ({ active: false, process_alive: false, connected: false, effector: null });
      let finish, stops = 0;
      api.moduleStop = async () => { stops++; await new Promise((resolve) => { finish = resolve; }); };
      const first = consoleCtx(h).runtimeControls.stopProcessing.run();
      await h.settle();
      navigation(h, "Results").props.onClick(); await h.settle();
      assert.ok(component(h, "ResultsPage"));
      navigation(h, "Session").props.onClick(); await h.settle();
      const controls = consoleCtx(h).runtimeControls;
      assert.equal(controls.stopProcessing.pending, true);
      await controls.stopProcessing.run();
      assert.equal(stops, 1);
      finish(); await first; await h.settle();
      assert.equal(consoleCtx(h).runtimeControls.stopProcessing.pending, false);
    });
  } finally { signalConfigApi.get = originalSignal; }
});

test("Engine Stop and its pending state survive navigation during a connection request", async () => {
  const { signalConfigApi } = await server.ssrLoadModule("/src/api/signal-config.ts");
  const originalSignal = signalConfigApi.get;
  signalConfigApi.get = async () => null;
  try { await withSharedAcquisition(async ({ h, controller, calls }) => {
    api.stimulationStatus = async () => null;
    api.actuationStatus = async () => null;
    let finishConnect, finishStop;
    const connect = api.acqConnect;
    api.acqConnect = async (body) => { await new Promise((resolve) => { finishConnect = resolve; }); return connect(body); };
    api.engineStop = async () => { calls.push("engineStop"); await new Promise((resolve) => { finishStop = resolve; }); };
    const connecting = controller().connect.run(currentRequest()); await h.settle();
    const controls = () => consoleCtx(h).runtimeControls;
    const stopping = controls().stop.run(); await h.settle();
    navigation(h, "Results").props.onClick(); await h.settle();
    navigation(h, "Session").props.onClick(); await h.settle();
    assert.equal(controls().stop.pending, true);
    await controls().stop.run();
    assert.deepEqual(calls, ["engineStop"]);
    finishConnect(); await connecting; finishStop(); await stopping; await h.settle();
    assert.deepEqual(calls, ["engineStop", "connect"]);
    assert.equal(controller().pending, false);
    assert.equal(controls().stop.pending, false);
  }); } finally { signalConfigApi.get = originalSignal; }
});

test("offline desktop controls retain the result subscription used to reconnect", async () => {
  await withApp(async ({ h, resultSubscriptions }) => {
    assert.deepEqual(resultSubscriptions, ["server"]);
    assert.equal(elements(h.tree).find((node) => node.type === "fieldset").props.disabled, true);
  }, { desktopMode: true, connected: false });
});

test("connected source with cached metadata hydrates once via GET and survives page navigation", async () => {
  await withSharedAcquisition(async ({ h, source, calls, controller, listeners }) => {
    const cached = {
      source_id: "example.source/main@1.0.0",
      connection_id: "source-1",
      metadata: "Cached amplifier info",
      descriptor: {
        source_id: "example.source/main@1.0.0",
        connection_id: "source-1",
        sample_rate: 500,
        signal_channel_count: 2,
        output_row_count: 3,
        trigger_row_index: 2,
        channels: [],
        native_event: "final-row",
        provenance: "device-reported",
      },
      comparison: null,
    };
    api.acqMetadata = async () => { calls.push("metadata-get"); return structuredClone(cached); };
    api.acqMetadataRefresh = async () => assert.fail("Hydration must not trigger active metadata refresh");
    Object.assign(source, { connected: true, streaming: true, connection_id: "source-1", metadata_available: true });
    await controller().refresh(); await h.settle();
    assert.deepEqual(controller().metadata, cached);
    assert.deepEqual(calls, ["metadata-get"]);

    window.location.hash = "#processing"; listeners.get("hashchange")(); await h.settle();
    navigation(h, "Results").props.onClick(); await h.settle();
    navigation(h, "Session").props.onClick(); await h.settle();
    assert.deepEqual(controller().metadata, cached);
    assert.deepEqual(calls, ["metadata-get"]);

    source.streaming = false;
    await controller().refresh(); await h.settle();
    await controller().disconnect.run(); await h.settle();
    assert.equal(controller().metadata, null);
  });
});

test("reconnect retries failed module reads without replacing edited current values", async () => {
  await withApp(async ({ h }) => {
    const current = () => consoleCtx(h).current;
    current().set("acquisition.source", currentSource);
    await h.settle();
    const load = pluginConfigApi.module;
    pluginConfigApi.module = async () => { throw new Error("Authentication required"); };
    await current().reload("acquisition"); await h.settle();
    assert.equal(current().modules.acquisition.ready, false);
    h.updateProps({ connected: false }); await h.settle();
    pluginConfigApi.module = load;
    const engineStatus = api.engineStatus;
    api.engineStatus = async () => ({ running: false });
    try {
      h.updateProps({ connected: true }); await h.settle();
      assert.equal(current().modules.acquisition.ready, true);
      assert.deepEqual(current().entries["acquisition.source"], currentSource);
    } finally { api.engineStatus = engineStatus; }
  }, { desktopMode: true });
});
