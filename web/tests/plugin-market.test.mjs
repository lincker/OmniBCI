/** Plugins navigation and exact package request contracts. */
import assert from "node:assert/strict";
import { after, test } from "node:test";
import { readFile } from "node:fs/promises";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";

const server = await createServer({ server: { middlewareMode: true, hmr: false, ws: false, watch: null } });
after(() => server.close());
const { default: App } = await server.ssrLoadModule("/src/App.tsx");
const { I18nProvider } = await server.ssrLoadModule("/src/i18n.tsx");
const { PluginMarket } = await server.ssrLoadModule("/src/features/plugins/PluginMarket.tsx");
const { DecoderDeveloperGuide } = await server.ssrLoadModule("/src/features/plugins/DecoderDeveloperGuide.tsx");
const { pluginMarketApi } = await server.ssrLoadModule("/src/api/plugin-market.ts");
globalThis.window = { location: { hash: "#plugins" }, localStorage: { getItem: () => "en" }, navigator: { language: "en" } };
Object.defineProperty(globalThis, "localStorage", { configurable: true, value: window.localStorage });
const render = (component, props) => renderToStaticMarkup(React.createElement(I18nProvider, null, React.createElement(component, props)));

test("Plugins hash opens the library without a routine configuration status bar", () => {
  const html = renderToStaticMarkup(React.createElement(I18nProvider, null, React.createElement(App)));
  assert.match(html, /aria-label="Plugins"[^>]*aria-current="page"/);
  assert.match(html, /<h1>Installed plugins<\/h1>/);
  assert.doesNotMatch(html, /aria-label="Configuration status"|Configuration details/);
  assert.match(html, /aria-label="Plugin library"/);
  assert.match(html, /Open Session/);
  assert.match(html, /Decoder developer guide/);
  assert.doesNotMatch(html, /<h1>New profile<\/h1>/);
});

test("offline Decoder guide downloads the executable starter and complete authoring guide", async () => {
  const html = render(DecoderDeveloperGuide);
  const downloads = [...html.matchAll(/href="data:text\/plain;charset=utf-8,([^"]*)" download="([^"]*)"/g)];
  const expected = new Map([
    ["manifest.toml", "../../examples/decoder_plugin/manifest.toml"],
    ["decoder.py", "../../examples/decoder_plugin/decoder.py"],
    ["default.schema.json", "../../examples/decoder_plugin/default.schema.json"],
    ["README.md", "../../examples/decoder_plugin/README.md"],
    ["plugin-development.md", "../../docs/plugin-development.md"],
  ]);
  assert.equal(downloads.length, expected.size);
  for (const [, encoded, name] of downloads) {
    assert.equal(decodeURIComponent(encoded.replaceAll("&#x27;", "'")), await readFile(new URL(expected.get(name), import.meta.url), "utf8"));
  }
  assert.match(html, /required_names/);
  assert.match(html, /min_sample_rate/);
  assert.match(html, /API v1 constructor/);
  assert.match(html, /input_signal: SignalInfo/);
  assert.match(html, /self\.input_signal\.channels/);
  assert.match(html, /decode\(window, is_final=False\)/);
  assert.match(html, /Abstention\(detail=…\)/);
  assert.match(html, /is_final=True/);
  assert.match(html, /end_marker or next_start/);
  assert.match(html, /optional hooks/);
  assert.match(html, /==1\.0\.0/);
  assert.match(html, /begin_epoch\(\)/);
  assert.match(html, /setup\(\)/);
  assert.match(html, /teardown\(\)/);
  assert.match(html, /omnibci-plugin validate/);
  assert.match(html, /omnibci-plugin package/);
  assert.match(html, /Session → Signal Processing → Decoder/);
  assert.match(html, /package\.engines\.omnibci/);
  assert.doesNotMatch(html, /API 2|ProcessingContext|DecodeInfo|signal_input_contract|for_new_epoch|latest_samples|latest_raw_segment|not version ranges/);
  assert.doesNotMatch(html, /href="https?:/);
});

test("Settings exposes Logs alongside General and retains console preferences", () => {
  const previousHash = window.location.hash;
  window.location.hash = "#general";
  try {
    const html = renderToStaticMarkup(React.createElement(I18nProvider, null, React.createElement(App)));
    assert.match(html, /aria-label="Settings"[^>]*aria-current="page"/);
    assert.match(html, /<h1\b[^>]*>General settings<\/h1>/);
    assert.match(html, />Logs<\/span>/);
    assert.match(html, /aria-label="Interface language"/);
    assert.match(html, /aria-label="Appearance"/);
    assert.doesNotMatch(html, /Advanced|Active application configuration|Edit application configuration|Save as/);
  } finally { window.location.hash = previousHash; }
});

test("an unsettled runtime blocks installation while the library remains readable", () => {
  const html = render(PluginMarket, { runtimeBusy: true });
  assert.match(html, /Package changes are temporarily unavailable/);
  assert.match(html, /<button disabled="">[\s\S]*?Install ZIP…<\/button>/);
  assert.match(html, /aria-label="Search plugins"/);
  const ready = render(PluginMarket, { runtimeBusy: false });
  const installButton = [...ready.matchAll(/<button\b([^>]*)>([\s\S]*?)<\/button>/g)]
    .find(([, , body]) => body.includes("Install ZIP…"));
  assert.ok(installButton);
  assert.doesNotMatch(installButton[1], /disabled/);
});

test("package actions send exact identities and local ZIP bytes to the server", async () => {
  const requests = [];
  const previous = globalThis.fetch;
  globalThis.fetch = async (path, options) => {
    requests.push({ path, ...options });
    return new Response(JSON.stringify({ success: true, message: "ok", data: {} }), { status: 200 });
  };
  try {
    const archive = new File(["archive-bytes"], "plugin.zip", { type: "application/zip" });
    await pluginMarketApi.upload(archive);
    await pluginMarketApi.install({ package_id: "Example.multi", version: "2.0.0", download_url: "https://untrusted.example/ignored.zip" });
    await pluginMarketApi.setEnabled({ package_id: "Example.multi", version: "2.0.0" }, true);
    assert.equal(requests[0].path, "/api/v1/plugin-packages/install");
    assert.equal(new Headers(requests[0].headers).get("Content-Type"), "application/zip");
    assert.equal(requests[0].body, archive);
    assert.equal(requests[1].path, "/api/v1/market/install");
    assert.deepEqual(JSON.parse(requests[1].body), { package_id: "Example.multi", version: "2.0.0" });
    assert.equal(requests[2].path, "/api/v1/plugin-packages/Example.multi/2.0.0/enabled");
    assert.deepEqual(JSON.parse(requests[2].body), { enabled: true });
  } finally { globalThis.fetch = previous; }
});

test("creating a version profile carries its reviewed source revision without applying it", async () => {
  const requests = [];
  const previous = globalThis.fetch;
  globalThis.fetch = async (path, options) => {
    requests.push({ path, ...options });
    return new Response(JSON.stringify({ success: true, message: "ok", data: {} }), { status: 200 });
  };
  try {
    const body = { source_profile_id: "source-profile", target_version: "2.0.0", name: "Updated decoder", expected_source_revision: 3 };
    await pluginMarketApi.createVersionProfile(body);
    assert.equal(requests.length, 1);
    assert.equal(requests[0].path, "/api/v1/plugin-packages/version-profiles");
    assert.deepEqual(JSON.parse(requests[0].body), body);
  } finally { globalThis.fetch = previous; }
});

const { translate } = await server.ssrLoadModule("/src/i18n.tsx");
const { pluginConfigApi } = await server.ssrLoadModule("/src/api/plugin-config.ts");
const english = { language: "en", t: (key, params) => translate("en", key, params) };
const sameDependencies = (a, b) => !!a && !!b && a.length === b.length && a.every((value, i) => Object.is(value, b[i]));
const elements = (tree) => Array.isArray(tree) ? tree.flatMap(elements)
  : React.isValidElement(tree) ? [tree, ...elements(tree.props.children)] : [];
const content = (tree) => Array.isArray(tree) ? tree.map(content).join("")
  : React.isValidElement(tree) ? content(tree.props.children) : tree == null || typeof tree === "boolean" ? "" : String(tree);

async function withMarket(action, { empty = false, contributions = null } = {}) {
  const originalMarket = { ...pluginMarketApi }, originalConfig = { ...pluginConfigApi };
  const items = contributions ?? [{ kind: "epoch_detector", selection: { package_id: "example.events", version: "1.0.0", contribution_id: "edge-detector" } }];
  pluginMarketApi.installed = async () => empty ? [] : [{ package_id: "example.events", version: "1.0.0", label: "Event tools",
    description: "Marker windows", enabled: true, available: true, references: [], contributions: items }];
  pluginMarketApi.catalog = async () => empty ? [] : [{ package_id: "example.events", version: "2.0.0", display_name: "Event tools",
    repository_id: "official", description: "Marker windows", size: 1024, platforms: [], contributions: items }];
  pluginConfigApi.profiles = async () => [];
  const hooks = []; let cursor = 0, dirty = true, tree, effects = [];
  const dispatcher = {
    useContext: () => english,
    useState(initial) {
      const i = cursor++; if (!hooks[i]) hooks[i] = { value: typeof initial === "function" ? initial() : initial };
      return [hooks[i].value, (next) => { const value = typeof next === "function" ? next(hooks[i].value) : next;
        if (!Object.is(value, hooks[i].value)) { hooks[i].value = value; dirty = true; } }];
    },
    useReducer(reducer, initial, init) {
      const i = cursor++;
      hooks[i] ??= { value: init ? init(initial) : initial, reducer };
      hooks[i].reducer = reducer;
      hooks[i].dispatch ??= (action) => {
        const value = hooks[i].reducer(hooks[i].value, action);
        if (!Object.is(value, hooks[i].value)) { hooks[i].value = value; dirty = true; }
      };
      return [hooks[i].value, hooks[i].dispatch];
    },
    useRef(initial) { const i = cursor++; return hooks[i] ??= { current: initial }; },
    useCallback(fn, deps) { const i = cursor++; if (!sameDependencies(hooks[i]?.deps, deps)) hooks[i] = { value: fn, deps }; return hooks[i].value; },
    useEffect(fn, deps) { const i = cursor++; if (!sameDependencies(hooks[i]?.deps, deps)) {
      const cleanup = hooks[i]?.cleanup; hooks[i] = { deps }; effects.push(() => { cleanup?.(); hooks[i].cleanup = fn(); });
    } },
  };
  const harness = {
    get tree() { return tree; },
    async settle() {
      for (let round = 0; round < 24; round += 1) {
        if (dirty) {
          const internal = React.__SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED.ReactCurrentDispatcher;
          const previous = internal.current; internal.current = dispatcher; cursor = 0; dirty = false;
          try { tree = PluginMarket({}); } finally { internal.current = previous; }
          const pending = effects; effects = []; pending.forEach((fn) => fn());
        }
        await Promise.resolve();
      }
      assert.equal(dirty, false);
    },
    async search(value) { elements(tree).find((el) => el.type === "input" && el.props.type === "search").props.onChange({ target: { value } }); await this.settle(); },
    async click(label) { const target = elements(tree).find((el) => el.type === "button" && content(el) === label);
      assert.ok(target, `Missing button: ${label}`); target.props.onClick(); await this.settle(); },
  };
  try { await harness.settle(); await action(harness); }
  finally { hooks.forEach((hook) => hook?.cleanup?.()); Object.assign(pluginMarketApi, originalMarket); Object.assign(pluginConfigApi, originalConfig); }
}

test("package search matches descriptions and capability IDs in installed and repository lists", async () => {
  await withMarket(async (harness) => {
    await harness.search("  MARKER windows ");
    assert.equal(elements(harness.tree).filter((el) => el.type === "article").length, 1);
    assert.match(content(harness.tree), /Showing 1 of 1 installed versions/);
    await harness.search("edge-detector");
    assert.equal(elements(harness.tree).filter((el) => el.type === "article").length, 1);
    await harness.click("Repository");
    await harness.search("epoch_detector");
    assert.equal(elements(harness.tree).filter((el) => el.type === "article").length, 1);
    assert.match(content(harness.tree), /Showing 1 of 1 repository versions/);
    await harness.search("edge-detector");
    assert.equal(elements(harness.tree).filter((el) => el.type === "article").length, 1);
  });
});

test("package searches persist by tab and clear without changing the list scope", async () => {
  await withMarket(async (harness) => {
    await harness.search("no-match");
    assert.match(content(harness.tree), /No installed versions match your search/);
    assert.match(content(harness.tree), /Showing 0 of 1 installed versions/);
    await harness.click("Repository");
    await harness.search("2.0.0");
    await harness.click("Installed1");
    assert.match(content(harness.tree), /No installed versions match your search/);
    await harness.click("Clear search");
    assert.equal(elements(harness.tree).filter((el) => el.type === "article").length, 1);
    await harness.click("Repository");
    assert.equal(elements(harness.tree).find((el) => el.type === "input" && el.props.type === "search").props.value, "2.0.0");
  });
});

test("an empty package inventory does not claim the search hid existing versions", async () => {
  await withMarket(async (harness) => {
    await harness.search("missing");
    assert.doesNotMatch(content(harness.tree), /match your search/);
    await harness.click("Repository");
    await harness.search("missing");
    assert.doesNotMatch(content(harness.tree), /match your search/);
  }, { empty: true });
});


test("multi-contribution packages appear under every derived module category", async () => {
  const contributions = [
    { kind: "acquisition", selection: { package_id: "example.events", version: "1.0.0", contribution_id: "reader" } },
    { kind: "trigger", selection: { package_id: "example.events", version: "1.0.0", contribution_id: "trigger" } },
  ];
  await withMarket(async (h) => {
    await h.click("acquisition");
    assert.match(content(h.tree), /Showing 1 of 1 installed versions/);
    await h.click("stimulation");
    assert.match(content(h.tree), /Showing 1 of 1 installed versions/);
    await h.click("Signal Processing");
    assert.match(content(h.tree), /Showing 0 of 1 installed versions/);
    await h.click("Repository");
    await h.click("acquisition");
    assert.match(content(h.tree), /Showing 1 of 1 repository versions/);
    await h.click("stimulation");
    assert.match(content(h.tree), /Showing 1 of 1 repository versions/);
  }, { contributions });
});

test("domain tabs filter exact package versions in installed and repository views", async () => {
  await withMarket(async (h) => {
    await h.click("acquisition");
    assert.match(content(h.tree), /Showing 0 of 1 installed versions/);
    await h.click("Signal Processing");
    assert.match(content(h.tree), /Showing 1 of 1 installed versions/);
    await h.click("Repository");
    assert.match(content(h.tree), /Showing 1 of 1 repository versions/);
    await h.click("stimulation");
    assert.match(content(h.tree), /Showing 0 of 1 repository versions/);
  });
});

test("valid remote-only packages can be enabled and version-profiled while broken packages stay blocked", async () => {
  const originalMarket = { ...pluginMarketApi }, originalConfig = { ...pluginConfigApi };
  const contributions = [{ kind: "effector", selection: { package_id: "acme.win_arm", version: "2.0.0", contribution_id: "arm" } }];
  const brokenContributions = [{ kind: "effector", selection: { package_id: "acme.broken", version: "1.0.0", contribution_id: "arm" } }];
  let remoteEnabled = false;
  const setEnabledCalls = [];
  const createCalls = [];

  pluginMarketApi.installed = async () => [
    {
      package_id: "acme.win_arm", version: "2.0.0", label: "Win Arm",
      description: "Windows effector", enabled: remoteEnabled, available: false, error: null,
      references: [], contributions,
    },
    {
      package_id: "acme.broken", version: "1.0.0", label: "Broken Arm",
      description: "Invalid manifest", enabled: false, available: false, error: "Invalid manifest",
      references: [], contributions: brokenContributions,
    },
  ];
  pluginMarketApi.catalog = async () => [];
  pluginConfigApi.profiles = async () => [
    {
      profile_id: "p1", name: "Win Arm v1", kind: "effector", revision: 2,
      selection: { package_id: "acme.win_arm", version: "1.0.0", contribution_id: "arm" },
      parameters: {}, configuration_version: 1,
    },
    {
      profile_id: "p2", name: "Broken v0", kind: "effector", revision: 1,
      selection: { package_id: "acme.broken", version: "0.9.0", contribution_id: "arm" },
      parameters: {}, configuration_version: 1,
    },
  ];
  pluginMarketApi.setEnabled = async (pkg, enabled) => {
    setEnabledCalls.push([pkg.package_id, pkg.version, enabled]);
    remoteEnabled = enabled;
    return {};
  };
  pluginMarketApi.propose = async (request) => ({
    name: request.name,
    selection: { package_id: "acme.win_arm", version: request.target_version, contribution_id: "arm" },
    parameters: {},
    configuration_version: 1,
    source_revision: 2,
    target_enabled: remoteEnabled,
  });
  pluginMarketApi.createVersionProfile = async (request) => {
    createCalls.push(request);
    return {};
  };

  const hooks = []; let cursor = 0, dirty = true, tree, effects = [];
  const dispatcher = {
    useContext: () => english,
    useState(initial) {
      const i = cursor++; if (!hooks[i]) hooks[i] = { value: typeof initial === "function" ? initial() : initial };
      return [hooks[i].value, (next) => { const value = typeof next === "function" ? next(hooks[i].value) : next;
        if (!Object.is(value, hooks[i].value)) { hooks[i].value = value; dirty = true; } }];
    },
    useReducer(reducer, initial, init) {
      const i = cursor++;
      hooks[i] ??= { value: init ? init(initial) : initial, reducer };
      hooks[i].reducer = reducer;
      hooks[i].dispatch ??= (action) => {
        const value = hooks[i].reducer(hooks[i].value, action);
        if (!Object.is(value, hooks[i].value)) { hooks[i].value = value; dirty = true; }
      };
      return [hooks[i].value, hooks[i].dispatch];
    },
    useRef(initial) { const i = cursor++; return hooks[i] ??= { current: initial }; },
    useCallback(fn, deps) { const i = cursor++; if (!sameDependencies(hooks[i]?.deps, deps)) hooks[i] = { value: fn, deps }; return hooks[i].value; },
    useEffect(fn, deps) { const i = cursor++; if (!sameDependencies(hooks[i]?.deps, deps)) {
      const cleanup = hooks[i]?.cleanup; hooks[i] = { deps }; effects.push(() => { cleanup?.(); hooks[i].cleanup = fn(); });
    } },
  };
  const settle = async () => {
    for (let round = 0; round < 24; round += 1) {
      if (dirty) {
        const internal = React.__SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED.ReactCurrentDispatcher;
        const previous = internal.current; internal.current = dispatcher; cursor = 0; dirty = false;
        try { tree = PluginMarket({}); } finally { internal.current = previous; }
        const pending = effects; effects = []; pending.forEach((fn) => fn());
      }
      await Promise.resolve();
    }
    assert.equal(dirty, false);
  };
  const card = (name) => elements(tree).find((el) => el.type === "article" && content(el).includes(name));
  const buttonIn = (node, label) => elements(node).find((el) => el.type === "button" && content(el) === label);

  try {
    await settle();
    const remoteCard = card("Win Arm");
    const brokenCard = card("Broken Arm");
    assert.match(content(remoteCard), /compatible external nodes/);
    assert.equal(buttonIn(remoteCard, "Enable").props.disabled, false);
    assert.equal(buttonIn(remoteCard, "Create version profile…").props.disabled, false);
    assert.equal(buttonIn(brokenCard, "Enable").props.disabled, true);
    assert.equal(buttonIn(brokenCard, "Create version profile…").props.disabled, true);

    // Previewing before enablement keeps Create new profile disabled.
    buttonIn(remoteCard, "Create version profile…").props.onClick();
    await settle();
    buttonIn(tree, "Preview version change").props.onClick();
    await settle();
    assert.equal(buttonIn(tree, "Create new profile").props.disabled, true);

    // Enable the remote-only package, re-preview, and save the version profile.
    buttonIn(card("Win Arm"), "Enable").props.onClick();
    await settle();
    assert.deepEqual(setEnabledCalls, [["acme.win_arm", "2.0.0", true]]);
    buttonIn(tree, "Preview version change").props.onClick();
    await settle();
    assert.equal(buttonIn(tree, "Create new profile").props.disabled, false);

    // Editing the draft invalidates the reviewed proposal until previewed again.
    const nameInput = elements(tree).find((el) => el.type === "input" && el.props.maxLength === 64);
    nameInput.props.onChange({ target: { value: "Win Arm v2 custom" } });
    await settle();
    assert.equal(buttonIn(tree, "Create new profile"), undefined);
    buttonIn(tree, "Preview version change").props.onClick();
    await settle();
    buttonIn(tree, "Create new profile").props.onClick();
    await settle();
    assert.equal(createCalls.length, 1);
    assert.equal(createCalls[0].target_version, "2.0.0");
    assert.equal(createCalls[0].name, "Win Arm v2 custom");
  } finally {
    hooks.forEach((hook) => hook?.cleanup?.());
    Object.assign(pluginMarketApi, originalMarket);
    Object.assign(pluginConfigApi, originalConfig);
  }
});

test("PluginMarket rejects obsolete proposals, invalidates proposals on disable/remove, and localizes malformed JSON live", async () => {
  const originalMarket = { ...pluginMarketApi }, originalConfig = { ...pluginConfigApi };
  const chinese = { language: "zh", t: (key, params) => translate("zh", key, params) };
  const contributions = [{ kind: "effector", selection: { package_id: "acme.demo", version: "2.0.0", contribution_id: "arm" } }];
  let enabled = true;
  let present = true;
  let sourceRevision = 2;
  let pendingPropose = null;

  pluginMarketApi.installed = async () => present ? [{
    package_id: "acme.demo", version: "2.0.0", label: "Demo",
    description: "Demo effector", enabled, available: true, error: null,
    references: [], contributions,
  }] : [];
  pluginMarketApi.catalog = async () => [];
  pluginConfigApi.profiles = async () => [{
    profile_id: "p1", name: "Demo v1", kind: "effector", revision: sourceRevision,
    selection: { package_id: "acme.demo", version: "1.0.0", contribution_id: "arm" },
    parameters: { gain: 1 }, configuration_version: 1,
  }];
  pluginMarketApi.setEnabled = async (_pkg, next) => { enabled = next; return {}; };
  pluginMarketApi.remove = async () => { present = false; return {}; };
  pluginMarketApi.propose = async (request) => {
    const result = {
      name: request.name,
      selection: { package_id: "acme.demo", version: request.target_version, contribution_id: "arm" },
      parameters: request.parameters ?? { gain: 1 },
      configuration_version: 1,
      source_revision: sourceRevision,
      target_enabled: enabled,
    };
    if (pendingPropose) {
      await pendingPropose.promise;
    }
    return result;
  };

  let activeLocale = chinese;
  const hooks = []; let cursor = 0, dirty = true, tree, effects = [];
  const dispatcher = {
    useContext: () => activeLocale,
    useState(initial) {
      const i = cursor++; if (!hooks[i]) hooks[i] = { value: typeof initial === "function" ? initial() : initial };
      return [hooks[i].value, (next) => { const value = typeof next === "function" ? next(hooks[i].value) : next;
        if (!Object.is(value, hooks[i].value)) { hooks[i].value = value; dirty = true; } }];
    },
    useReducer(reducer, initial, init) {
      const i = cursor++;
      hooks[i] ??= { value: init ? init(initial) : initial, reducer };
      hooks[i].reducer = reducer;
      hooks[i].dispatch ??= (action) => {
        const value = hooks[i].reducer(hooks[i].value, action);
        if (!Object.is(value, hooks[i].value)) { hooks[i].value = value; dirty = true; }
      };
      return [hooks[i].value, hooks[i].dispatch];
    },
    useRef(initial) { const i = cursor++; return hooks[i] ??= { current: initial }; },
    useCallback(fn, deps) { const i = cursor++; if (!sameDependencies(hooks[i]?.deps, deps)) hooks[i] = { value: fn, deps }; return hooks[i].value; },
    useEffect(fn, deps) { const i = cursor++; if (!sameDependencies(hooks[i]?.deps, deps)) {
      const cleanup = hooks[i]?.cleanup; hooks[i] = { deps }; effects.push(() => { cleanup?.(); hooks[i].cleanup = fn(); });
    } },
  };
  const settle = async () => {
    for (let round = 0; round < 24; round += 1) {
      if (dirty) {
        const internal = React.__SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED.ReactCurrentDispatcher;
        const previous = internal.current; internal.current = dispatcher; cursor = 0; dirty = false;
        try { tree = PluginMarket({}); } finally { internal.current = previous; }
        const pending = effects; effects = []; pending.forEach((fn) => fn());
      }
      await Promise.resolve();
    }
    assert.equal(dirty, false);
  };
  const buttonIn = (node, label) => elements(node).find((el) => el.type === "button" && content(el) === label);

  try {
    await settle();
    // 1. Open draft in zh, enter malformed JSON -> shows localized Chinese parametersError (never raw SyntaxError),
    // and live-retranslates when switching to en.
    buttonIn(tree, translate("zh", "market.createVersionProfile")).props.onClick();
    await settle();
    elements(tree).find((el) => el.type === "input" && el.props.type === "checkbox").props.onChange({ target: { checked: true } });
    await settle();
    elements(tree).find((el) => el.type === "textarea").props.onChange({ target: { value: "{bad json" } });
    await settle();
    buttonIn(tree, translate("zh", "market.preview")).props.onClick();
    await settle();
    assert.match(content(tree), new RegExp(translate("zh", "market.parametersError")));
    assert.doesNotMatch(content(tree), /Expected property name|JSON at position/i);
    activeLocale = english; dirty = true;
    await settle();
    assert.match(content(tree), /Parameters must be a JSON object/);

    // 2. Deferred proposal rejected when draft is edited in the same turn before propose resolves.
    elements(tree).find((el) => el.type === "input" && el.props.type === "checkbox").props.onChange({ target: { checked: false } });
    await settle();
    pendingPropose = Promise.withResolvers();
    const previewBtn = buttonIn(tree, "Preview version change");
    const nameInput = elements(tree).find((el) => el.type === "input" && el.props.maxLength === 64);
    previewBtn.props.onClick();
    nameInput.props.onChange({ target: { value: "Edited in same turn" } });
    pendingPropose.resolve();
    pendingPropose = null;
    await settle();
    assert.equal(buttonIn(tree, "Create new profile"), undefined, "Obsolete proposal must not attach to edited draft");

    // 3. Preview succeeds, then disabling package invalidates proposal so Create new profile disappears.
    buttonIn(tree, "Preview version change").props.onClick();
    await settle();
    assert.ok(buttonIn(tree, "Create new profile"));
    buttonIn(tree, "Disable").props.onClick();
    await settle();
    assert.equal(buttonIn(tree, "Create new profile"), undefined, "Disabling target must invalidate obsolete proposal");

    // 4. Removing target package closes the version draft.
    buttonIn(tree, "Remove").props.onClick();
    await settle();
    const dialog = elements(tree).find((el) => typeof el.type === "function" && el.type.name === "ConfigDialog");
    assert.ok(dialog);
    dialog.props.onConfirm();
    await settle();
    assert.equal(buttonIn(tree, "Preview version change"), undefined, "Removing target must close version draft");
  } finally {
    hooks.forEach((hook) => hook?.cleanup?.());
    Object.assign(pluginMarketApi, originalMarket);
    Object.assign(pluginConfigApi, originalConfig);
  }
});
