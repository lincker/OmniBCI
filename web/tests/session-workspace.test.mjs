/** Verify Session workspace SSR rendering, Engine container, and legacy route mapping. */
import assert from "node:assert/strict";
import { after, test } from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";

const server = await createServer({ server: { middlewareMode: true, hmr: false, ws: false, watch: null } });
after(() => server.close());

const { parseHashRoute, formatHashRoute } = await server.ssrLoadModule("/src/app/routes.ts");
const { I18nProvider } = await server.ssrLoadModule("/src/i18n.tsx");
const { default: App } = await server.ssrLoadModule("/src/App.tsx");

test("hash router maps legacy Setup and Run bookmarks into Session workspace and drawer", () => {
  assert.deepEqual(parseHashRoute(""), { space: "session", drawer: null, settingsPage: "general" });
  assert.deepEqual(parseHashRoute("#run"), { space: "session", drawer: null, settingsPage: "general" });
  assert.deepEqual(parseHashRoute("#session"), { space: "session", drawer: null, settingsPage: "general" });
  assert.deepEqual(parseHashRoute("#acquisition"), { space: "session", drawer: "acquisition", settingsPage: "general" });
  assert.deepEqual(parseHashRoute("#processing"), { space: "session", drawer: "processing", settingsPage: "general" });
  assert.deepEqual(parseHashRoute("#stimulation"), { space: "session", drawer: "stimulation", settingsPage: "general" });
  assert.deepEqual(parseHashRoute("#actuation"), { space: "session", drawer: "actuation", settingsPage: "general" });
  assert.deepEqual(parseHashRoute("#results"), { space: "results", drawer: null, settingsPage: "general" });
  assert.deepEqual(parseHashRoute("#plugins"), { space: "plugins", drawer: null, settingsPage: "general" });
  assert.deepEqual(parseHashRoute("#general"), { space: "settings", drawer: null, settingsPage: "general" });
  assert.deepEqual(parseHashRoute("#logs"), { space: "settings", drawer: null, settingsPage: "logs" });

  assert.equal(formatHashRoute({ space: "session", drawer: null, settingsPage: "general" }), "#session");
  assert.equal(formatHashRoute({ space: "session", drawer: "stimulation", settingsPage: "general" }), "#stimulation");
  assert.equal(formatHashRoute({ space: "settings", drawer: null, settingsPage: "logs" }), "#logs");
});

test("Session workspace renders Engine group, independent nodes, and live results side panel", () => {
  globalThis.window = {
    location: { hash: "#session" },
    navigator: { language: "en" },
    localStorage: { getItem: () => "en" },
  };
  const html = renderToStaticMarkup(React.createElement(I18nProvider, null, React.createElement(App)));
  assert.match(html, /Experiment pipeline/);
  assert.match(html, /aria-label="Engine controls"/);
  assert.match(html, /id="pipeline-node-acquisition"/);
  assert.match(html, /id="pipeline-node-processing"/);
  assert.match(html, /id="pipeline-node-stimulation"/);
  assert.match(html, /id="pipeline-node-actuation"/);
  assert.match(html, /Live results/);

  globalThis.window = {
    location: { hash: "#acquisition" },
    navigator: { language: "zh" },
    localStorage: { getItem: () => "zh" },
  };
  const zhDrawerHtml = renderToStaticMarkup(React.createElement(I18nProvider, null, React.createElement(App)));
  assert.match(zhDrawerHtml, /实验流程/);
  assert.match(zhDrawerHtml, /class="ui-drawer"/);
  assert.match(zhDrawerHtml, /采集数据源/);
});
