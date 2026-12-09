/** Effector target-mapping pure domain helpers, editor interactions, and binding serialization. */
import assert from "node:assert/strict";
import { after, test } from "node:test";
import React from "react";
import { createServer } from "vite";

const server = await createServer({ server: { middlewareMode: true, hmr: false, ws: false, watch: null } });
after(() => server.close());

const { translate } = await server.ssrLoadModule("/src/i18n.tsx");
const english = { language: "en", t: (key, params) => translate("en", key, params) };
const { emptyTargetMapping, bindTarget, targetMappingErrors } = await server.ssrLoadModule("/src/domain/target-mapping.ts");
const { currentBindings } = await server.ssrLoadModule("/src/hooks/useCurrentConfiguration.ts");
const { TargetMappingEditor } = await server.ssrLoadModule("/src/features/session/TargetMapping.tsx");
const { pluginConfigApi } = await server.ssrLoadModule("/src/api/plugin-config.ts");

const actions = [
  { action_id: "move_up", label: "Move up" },
  { action_id: "move_down", label: "Move down" },
  { action_id: "confirm", label: "Confirm" },
];
const decoderSelection = { package_id: "omnibci.command10_fbcca", contribution_id: "default", version: "0.1.0" };
const effectorSelection = { package_id: "omnibci.logger", contribution_id: "default", version: "0.1.0" };

function walk(node, visit) {
  if (!node || typeof node !== "object") return;
  if (Array.isArray(node)) { node.forEach((child) => walk(child, visit)); return; }
  visit(node);
  walk(node.props?.children, visit);
}

const findAll = (tree, predicate) => {
  const matches = [];
  walk(tree, (node) => { if (predicate(node)) matches.push(node); });
  return matches;
};

const dependenciesEqual = (a, b) => a && b && a.length === b.length && a.every((v, i) => Object.is(v, b[i]));

function renderEditor(initialProps) {
  const hooks = [];
  let cursor = 0, dirty = true, tree, effects = [];
  const props = { ...initialProps };
  const dispatcher = {
    useContext: () => english,
    useState(initial) {
      const index = cursor++;
      hooks[index] ??= { value: typeof initial === "function" ? initial() : initial };
      return [hooks[index].value, (next) => {
        const value = typeof next === "function" ? next(hooks[index].value) : next;
        if (!Object.is(value, hooks[index].value)) { hooks[index].value = value; dirty = true; }
      }];
    },
    useEffect(effect, deps) {
      const index = cursor++, previous = hooks[index];
      if (!previous || !dependenciesEqual(previous.deps, deps)) {
        hooks[index] = { deps, cleanup: previous?.cleanup };
        effects.push(() => { hooks[index].cleanup?.(); hooks[index].cleanup = effect(); });
      }
    },
  };
  return {
    get tree() { return tree; },
    update(patch) { Object.assign(props, patch); dirty = true; },
    async settle() {
      for (let round = 0; round < 20; round += 1) {
        if (dirty) {
          const internals = React.__SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED.ReactCurrentDispatcher;
          const previous = internals.current;
          internals.current = dispatcher; cursor = 0; dirty = false;
          try { tree = TargetMappingEditor(props); } finally { internals.current = previous; }
        }
        if (effects.length) {
          const pending = effects; effects = [];
          pending.forEach((fn) => fn());
        }
        await new Promise((resolve) => setTimeout(resolve, 0));
        if (!dirty && !effects.length) break;
      }
      return tree;
    },
  };
}

test("bindTarget sorts bindings, allows many-to-one, and clears unbound targets", () => {
  let mapping = emptyTargetMapping();
  mapping = bindTarget(mapping, 5, "confirm");
  mapping = bindTarget(mapping, 1, "move_up");
  mapping = bindTarget(mapping, 2, "move_up");
  assert.deepEqual(mapping, {
    schema_version: 1,
    bindings: [
      { target_id: 1, action_id: "move_up" },
      { target_id: 2, action_id: "move_up" },
      { target_id: 5, action_id: "confirm" },
    ],
  });
  mapping = bindTarget(mapping, 1, "move_down");
  mapping = bindTarget(mapping, 2, null);
  assert.deepEqual(mapping.bindings, [
    { target_id: 1, action_id: "move_down" },
    { target_id: 5, action_id: "confirm" },
  ]);
});

test("targetMappingErrors catches invalid target IDs, duplicates, and undeclared actions", () => {
  assert.deepEqual(
    targetMappingErrors({ schema_version: 1, bindings: [{ target_id: 1, action_id: "move_up" }] }, actions, english.t),
    [],
  );
  assert.equal(
    targetMappingErrors({ schema_version: 1, bindings: [{ target_id: -1, action_id: "move_up" }] }, actions, english.t).length,
    1,
  );
  assert.equal(
    targetMappingErrors(
      { schema_version: 1, bindings: [{ target_id: 1, action_id: "move_up" }, { target_id: 1, action_id: "confirm" }] },
      actions,
      english.t,
    ).length,
    1,
  );
  assert.equal(
    targetMappingErrors({ schema_version: 1, bindings: [{ target_id: 1, action_id: "fly" }] }, actions, english.t).length,
    1,
  );
});

test("currentBindings includes target_mapping for actuation.effector", () => {
  const mapping = { schema_version: 1, bindings: [{ target_id: 1, action_id: "move_up" }] };
  const bindings = currentBindings(
    "actuation",
    {
      "actuation.effector": {
        profile: null,
        selection: effectorSelection,
        configurationVersion: 1,
        plugin: JSON.stringify([effectorSelection.package_id, effectorSelection.contribution_id, effectorSelection.version]),
        name: "",
        parameters: {},
        processingInput: null,
        targetMapping: mapping,
      },
    },
    [],
    null,
  );
  assert.equal(bindings.length, 1);
  assert.deepEqual(bindings[0].target_mapping, mapping);
});

test("TargetMappingEditor loads decoder targets and updates bindings on selection", async () => {
  const originalCatalog = pluginConfigApi.catalog;
  pluginConfigApi.catalog = async () => [{
    selection: decoderSelection,
    kind: "decoder",
    label: "10-command SSVEP FBCCA",
    description: null,
    schema: null,
    configuration_version: 1,
    available: true,
    controls: {},
    targets: [
      { target_id: 1, label: "Up" },
      { target_id: 2, label: "Down" },
    ],
    actions: [],
  }];
  try {
    let latest = emptyTargetMapping();
    const view = renderEditor({
      value: latest,
      busy: false,
      actions,
      decoderSelection,
      onChange: (next) => { latest = next; view.update({ value: next }); },
    });
    await view.settle();
    const selects = findAll(view.tree, (node) => node.type === "select" && node.props["aria-label"]?.includes("1 · Up"));
    assert.equal(selects.length, 1);
    selects[0].props.onChange({ target: { value: "move_up" } });
    await view.settle();
    assert.deepEqual(latest, { schema_version: 1, bindings: [{ target_id: 1, action_id: "move_up" }] });
  } finally {
    pluginConfigApi.catalog = originalCatalog;
  }
});

test("targetMappingErrors accepts 0 and MAX_SAFE_INTEGER and rejects 2**53", () => {
  assert.deepEqual(
    targetMappingErrors(
      { schema_version: 1, bindings: [{ target_id: 0, action_id: "move_up" }, { target_id: Number.MAX_SAFE_INTEGER, action_id: "confirm" }] },
      actions,
      english.t,
    ),
    [],
  );
  assert.equal(
    targetMappingErrors(
      { schema_version: 1, bindings: [{ target_id: Number.MAX_SAFE_INTEGER + 1, action_id: "move_up" }] },
      actions,
      english.t,
    ).length,
    1,
  );
});

test("TargetMappingEditor resets manual action across effector switches and empty action lists", async () => {
  let latest = emptyTargetMapping();
  const view = renderEditor({
    value: latest,
    busy: false,
    actions,
    decoderSelection: null,
    onChange: (next) => { latest = next; view.update({ value: next }); },
  });
  await view.settle();

  const manualSelect = () => findAll(view.tree, (node) => node.type === "select" && node.props["aria-label"] === "Action")[0];
  const targetInput = () => findAll(view.tree, (node) => node.type === "input" && node.props["aria-label"] === "Add target ID")[0];
  const addButton = () => findAll(view.tree, (node) => node.type === "button" && node.props.children === "Add")[0];

  manualSelect().props.onChange({ target: { value: "confirm" } });
  await view.settle();
  assert.equal(manualSelect().props.value, "confirm");

  // Switch to another effector package declaring only "run".
  view.update({ actions: [{ action_id: "run", label: "Run" }] });
  await view.settle();
  assert.equal(manualSelect().props.value, "run");

  targetInput().props.onChange({ target: { value: "7" } });
  await view.settle();
  assert.equal(addButton().props.disabled, false);
  addButton().props.onClick();
  await view.settle();
  assert.deepEqual(latest, { schema_version: 1, bindings: [{ target_id: 7, action_id: "run" }] });

  // Switch to a newer version of the same package with different actions.
  view.update({ actions: [{ action_id: "halt", label: "Halt" }] });
  await view.settle();
  assert.equal(manualSelect().props.value, "halt");
  targetInput().props.onChange({ target: { value: "8" } });
  await view.settle();
  addButton().props.onClick();
  await view.settle();
  assert.deepEqual(latest, {
    schema_version: 1,
    bindings: [{ target_id: 7, action_id: "run" }, { target_id: 8, action_id: "halt" }],
  });

  // Switch to an empty action list: Add control is removed/blocked.
  view.update({ actions: [] });
  await view.settle();
  assert.equal(addButton(), undefined);
});

test("TargetMappingEditor rejects fractional, scientific, negative and unsafe manual inputs without silent rounding", async () => {
  let latest = emptyTargetMapping();
  const view = renderEditor({
    value: latest,
    busy: false,
    actions,
    decoderSelection: null,
    onChange: (next) => { latest = next; view.update({ value: next }); },
  });
  await view.settle();

  const targetInput = () => findAll(view.tree, (node) => node.type === "input" && node.props["aria-label"] === "Add target ID")[0];
  const addButton = () => findAll(view.tree, (node) => node.type === "button" && node.props.children === "Add")[0];
  assert.equal(targetInput().props.type, "text");
  assert.equal(targetInput().props.inputMode, "numeric");

  for (const invalid of ["9007199254740990.9", "1.0000000000000001", "1e-400", "1.5", "-1", "9007199254740992"]) {
    targetInput().props.onChange({ target: { value: invalid } });
    await view.settle();
    assert.equal(addButton().props.disabled, true, `Expected Add disabled for ${invalid}`);
  }
  assert.deepEqual(latest.bindings, []);

  // Exact boundary values 0 and 9007199254740991 succeed and preserve exact integer IDs.
  for (const valid of ["0", "9007199254740991"]) {
    targetInput().props.onChange({ target: { value: valid } });
    await view.settle();
    assert.equal(addButton().props.disabled, false, `Expected Add enabled for ${valid}`);
    addButton().props.onClick();
    await view.settle();
  }
  assert.deepEqual(latest.bindings, [
    { target_id: 0, action_id: "move_up" },
    { target_id: 9007199254740991, action_id: "move_up" },
  ]);

  // Duplicate detection catches both identical text and leading-zero equivalents after parsing.
  for (const duplicate of ["0", "00", "9007199254740991"]) {
    targetInput().props.onChange({ target: { value: duplicate } });
    await view.settle();
    assert.equal(addButton().props.disabled, true, `Expected duplicate disabled for ${duplicate}`);
  }
});
