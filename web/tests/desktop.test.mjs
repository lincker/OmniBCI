/** Verify desktop boundaries with delayed responses and untrusted connection changes. */
import assert from "node:assert/strict";
import { after, beforeEach, test } from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";
import { readFile } from "node:fs/promises";

const server = await createServer({ server: { middlewareMode: true, hmr: false, ws: false, watch: null } });
const originalFetch = globalThis.fetch;
const originalWindow = globalThis.window;
after(async () => { globalThis.fetch = originalFetch; globalThis.window = originalWindow; await server.close(); });
const desktop = await server.ssrLoadModule("/src/platform/index.tsx");
const { requestApi, requestJson } = await server.ssrLoadModule("/src/api/transport.ts");
const { api } = await server.ssrLoadModule("/src/api/client.ts");
const { pluginConfigApi } = await server.ssrLoadModule("/src/api/plugin-config.ts");
const { pluginMarketApi } = await server.ssrLoadModule("/src/api/plugin-market.ts");
const { openResultsSocket } = await server.ssrLoadModule("/src/api/results-socket.ts");
const { SchemaForm, schemaErrors } = await server.ssrLoadModule("/src/shared/ui/SchemaForm.tsx");
const { default: App } = await server.ssrLoadModule("/src/App.tsx");
const { I18nProvider } = await server.ssrLoadModule("/src/i18n.tsx");
const { recordingPathMissing } = await server.ssrLoadModule("/src/hooks/useRuntimeControls.ts");
const ready = (id = "server-A", kind = "owned") => ({ id, kind, status: "ready", url: "http://127.0.0.1:49152", canChooseRecordingFile: true });
const deferred = () => { let resolve; const promise = new Promise((done) => { resolve = done; }); return { promise, resolve }; };
beforeEach(() => {
  globalThis.window = { omnibciDesktop: {}, localStorage: { getItem: () => "en" }, navigator: { language: "en" } };
  globalThis.fetch = originalFetch;
  desktop.setDesktopConnection(ready());
});

test("all REST entrypoints carry the current connection and preserve ZIP bytes", async () => {
  const requests = [];
  globalThis.fetch = async (path, init) => {
    requests.push({ path, ...init });
    return Response.json({ success: true, data: [] });
  };
  await api.engineStatus();
  await pluginConfigApi.profiles();
  const archive = new File([new Uint8Array([0, 255, 3, 7])], "plugin.zip", { type: "application/zip" });
  await pluginMarketApi.upload(archive);
  assert.equal(requests.length, 3);
  requests.forEach((request) => {
    assert.ok(request.path.startsWith("app://omnibci/api/v1/"), "Desktop development requests must not bypass the main-process proxy");
    assert.equal(request.headers.get("X-OmniBCI-Connection-Id"), "server-A");
    assert.equal(request.redirect, "error");
  });
  assert.equal(requests[2].body, archive);
  assert.equal(requests[2].headers.get("Content-Type"), "application/zip");
});

test("switching server aborts the request and discards a delayed consumed response", async () => {
  const body = deferred();
  const started = deferred();
  let signal;
  globalThis.fetch = async (_path, options) => {
    signal = options.signal;
    started.resolve();
    return { json: () => body.promise };
  };
  const request = requestJson("/api/v1/engine/status");
  await started.promise;
  desktop.setDesktopConnection(ready("server-B", "existing"));
  assert.equal(signal.aborted, true);
  body.resolve({ success: true, data: { server: "A" } });
  await assert.rejects(request, { name: "AbortError" });
});

test("a lost connection aborts pending work even when the same instance recovers", async () => {
  const body = deferred();
  const started = deferred();
  globalThis.fetch = async () => { started.resolve(); return { json: () => body.promise }; };
  const request = requestJson("/api/v1/engine/status");
  await started.promise;
  desktop.setDesktopConnection({ ...ready(), status: "failed" });
  desktop.setDesktopConnection(ready());
  body.resolve({ data: "stale" });
  await assert.rejects(request, { name: "AbortError" });
});

test("offline commands never reach fetch and interrupted writes are not retried", async () => {
  let calls = 0;
  globalThis.fetch = async () => { calls += 1; throw new TypeError("Connection reset"); };
  desktop.setDesktopConnection({ ...ready(), status: "failed" });
  await assert.rejects(api.engineStart(), /Reconnect before sending commands/);
  assert.equal(calls, 0);
  desktop.setDesktopConnection(ready());
  await assert.rejects(api.engineStart(), /may have applied the change/);
  assert.equal(calls, 1);
});

test("browser transport keeps same-origin API behavior without desktop headers", async () => {
  delete window.omnibciDesktop;
  globalThis.fetch = async (path, options) => {
    assert.equal(path, "/api/v1/engine/status");
    assert.equal(options.headers.has("X-OmniBCI-Connection-Id"), false);
    return Response.json({ success: true, data: { running: false } });
  };
  assert.deepEqual(await api.engineStatus(), { running: false });
});

test("the transport rejects arbitrary URLs without issuing a request", async () => {
  globalThis.fetch = async () => assert.fail("Unexpected request");
  await assert.rejects(requestApi("https://other.example/api/v1/config", {}, async () => null), /Invalid API path/);
});

test("desktop results subscriptions suppress old connection events and close once", () => {
  let deliver;
  let unsubscribed = 0;
  window.omnibciDesktop.subscribeResults = (id, listener) => {
    assert.equal(id, "server-A"); deliver = listener;
    return () => { unsubscribed += 1; };
  };
  const events = [];
  const socket = openResultsSocket((event) => events.push(event));
  deliver({ type: "open" });
  deliver({ type: "message", data: "first" });
  desktop.setDesktopConnection(ready("server-B"));
  deliver({ type: "message", data: "old server" });
  socket.close(); socket.close();
  deliver({ type: "message", data: "after close" });
  assert.deepEqual(events, [{ type: "open" }, { type: "message", data: "first" }, { type: "closed" }]);
  assert.equal(unsubscribed, 1);
});

test("desktop results subscription unsubscribes on closed even after connection switch", () => {
  let deliver;
  let unsubscribed = 0;
  window.omnibciDesktop.subscribeResults = (id, listener) => {
    assert.equal(id, "server-A"); deliver = listener;
    return () => { unsubscribed += 1; };
  };
  const events = [];
  const socket = openResultsSocket((event) => events.push(event));
  deliver({ type: "open" });
  desktop.setDesktopConnection(ready("server-B"));
  deliver({ type: "closed" });
  assert.equal(unsubscribed, 1);
  assert.deepEqual(events, [{ type: "open" }]);
  socket.close();
  assert.equal(unsubscribed, 1);
});

test("desktop results subscription releases synchronously closed bridge subscriptions once", () => {
  let unsubscribed = 0;
  window.omnibciDesktop.subscribeResults = (_id, listener) => {
    listener({ type: "closed" });
    return () => { unsubscribed += 1; };
  };
  const events = [];
  const socket = openResultsSocket((event) => events.push(event));
  assert.deepEqual(events, [{ type: "closed" }]);
  assert.equal(unsubscribed, 1);
  socket.close();
  assert.equal(unsubscribed, 1);
});

test("file fields offer native selection according to the connected Server capability", () => {
  const schema = { type: "object", required: ["path"], properties: {
    path: { type: "string", default: "", format: "path", "x-scope": "machine" },
  } };
  assert.deepEqual(schemaErrors(schema, { path: "" }), []);
  const render = () => renderToStaticMarkup(React.createElement(I18nProvider, null, React.createElement(SchemaForm, { schema, value: { path: "" }, onChange: () => {} })));
  assert.match(render(), /Browse…/);
  desktop.setDesktopConnection({ ...ready("remote", "existing"), canChooseRecordingFile: false });
  assert.doesNotMatch(render(), /Browse…/);
  assert.match(render(), /Path on the server computer/);
  delete window.omnibciDesktop;
  assert.doesNotMatch(render(), /Browse…/);
});

test("an offline desktop workspace keeps the current page visible with its controls disabled", () => {
  Object.assign(window, { location: { hash: "#run" }, localStorage: { getItem: () => "en" }, navigator: { language: "en" } });
  const render = (status) => renderToStaticMarkup(React.createElement(I18nProvider, null,
    React.createElement(App, { connected: status === "ready" })));
  const offline = render("failed");
  assert.match(offline, /Experiment pipeline/);
  assert.match(offline, /<fieldset class="desktop-control-guard" disabled=""/);
  assert.doesNotMatch(render("ready"), /<fieldset class="desktop-control-guard" disabled/);
});

test("the built-in manifest's qualified File Reader identity requires a recording before starting", async () => {
  const manifest = await readFile(new URL("../../omnibci/infrastructure/plugins/acquisition/file/manifest.toml", import.meta.url), "utf8");
  const identity = `${/^publisher = "([^"]+)"/m.exec(manifest)[1]}.${/^id = "([^"]+)"/m.exec(manifest)[1]}`;
  const selected = (path, packageId = identity) => ({ selection: { package_id: packageId }, parameters: { data_file_path: path } });
  assert.equal(identity, "omnibci.file_reader");
  for (const value of [undefined, "", "   "]) assert.equal(recordingPathMissing(selected(value)), true);
  assert.equal(recordingPathMissing(selected("/recordings/subject.cnt")), false);
  assert.equal(recordingPathMissing(selected("", "example.device")), false);
  assert.equal(recordingPathMissing(undefined), false);
});

test("live results and read controls use only results and acquisition endpoints", async () => {
  const paths = [];
  delete window.omnibciDesktop;
  globalThis.fetch = async (path, options) => {
    paths.push([path, options.method ?? "GET"]);
    return Response.json({ success: true, data: { generation: null, trials: [] } });
  };
  await api.results();
  await api.acqStreamStart();
  await api.acqStreamStop();
  assert.deepEqual(paths, [
    ["/api/v1/results", "GET"],
    ["/api/v1/acquisition/stream/start", "POST"],
    ["/api/v1/acquisition/stream/stop", "POST"],
  ]);
});
