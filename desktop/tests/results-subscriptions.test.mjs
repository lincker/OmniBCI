/** Exercise end-to-end main <-> preload <-> desktop-host results subscription lifecycle. */
import assert from "node:assert/strict";
import { after, beforeEach, test } from "node:test";
import { EventEmitter } from "node:events";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { build } from "esbuild";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

const temporary = await mkdtemp(path.join(tmpdir(), "omnibci-results-sub-tests-"));
after(async () => {
  delete globalThis.__resultsSubFixture;
  await rm(temporary, { recursive: true, force: true });
});

const ipcMainBus = new EventEmitter();
const ipcRendererBus = new EventEmitter();
const pendingIpc = new Set();
let exposedApi;

function enqueueIpc(fn) {
  let timer;
  const done = new Promise(resolve => {
    timer = setImmediate(() => {
      try { fn(); } finally {
        pendingIpc.delete(done);
        resolve();
      }
    });
  });
  pendingIpc.add(done);
  return timer;
}

async function flushIpc() {
  for (let i = 0; i < 20; i += 1) {
    if (pendingIpc.size === 0) {
      await new Promise(resolve => setImmediate(resolve));
      if (pendingIpc.size === 0) return;
    }
    await Promise.all(Array.from(pendingIpc));
  }
}

const mainFrame = { url: "app://omnibci/" };
const webContents = {
  mainFrame,
  setWindowOpenHandler() {},
  on() {},
  send(channel, payload) {
    enqueueIpc(() => ipcRendererBus.emit(channel, {}, payload));
  },
};
const trustedEvent = { sender: webContents, senderFrame: mainFrame };

const hooks = {
  userData: path.join(temporary, "user-data"),
  ipcMain: {
    handle() {},
    on(channel, handler) { ipcMainBus.on(channel, handler); },
  },
  ipcRenderer: {
    invoke: async () => undefined,
    on(channel, handler) { ipcRendererBus.on(channel, handler); },
    removeListener(channel, handler) { ipcRendererBus.removeListener(channel, handler); },
    send(channel, payload) {
      enqueueIpc(() => ipcMainBus.emit(channel, trustedEvent, payload));
    },
  },
  expose(_name, api) { exposedApi = api; },
  webContents,
  fetch: async url => {
    if (url.endsWith("/server/info")) {
      return Response.json({
        success: true,
        data: { desktop_api_version: 1, app_version: "1.0.0", instance_id: "srv-1", auth_enabled: true },
      });
    }
    throw new Error(`Unexpected fetch: ${url}`);
  },
};
globalThis.__resultsSubFixture = hooks;

const electronPlugin = {
  name: "electron-ipc-fixture",
  setup(builder) {
    builder.onResolve({ filter: /^electron$/ }, () => ({ path: "electron", namespace: "fixture" }));
    builder.onLoad({ filter: /.*/, namespace: "fixture" }, () => ({
      contents: `
        const h = globalThis.__resultsSubFixture;
        export const app = {
          setName() {},
          setPath() {},
          getLocale() { return "en-US"; },
          getPath() { return h.userData; },
          isPackaged: false,
          requestSingleInstanceLock() { return false; },
          quit() {},
          on() {},
          whenReady: () => Promise.resolve(),
        };
        export const protocol = { registerSchemesAsPrivileged() {} };
        export const session = {
          fromPartition() {
            return {
              setPermissionRequestHandler() {},
              protocol: { handle() {} },
            };
          },
        };
        export const BrowserWindow = class {
          constructor() { this.webContents = h.webContents; }
          isDestroyed() { return false; }
          on() {}
          once() {}
          show() {}
          async loadURL() {}
        };
        export const dialog = { async showMessageBox() { return { response: 0 }; }, async showOpenDialog() { return { canceled: true, filePaths: [] }; } };
        export const shell = { async openPath() { return ""; } };
        export const net = { fetch: (...args) => h.fetch(...args) };
        export const ipcMain = h.ipcMain;
        export const ipcRenderer = h.ipcRenderer;
        export const contextBridge = { exposeInMainWorld: (...args) => h.expose(...args) };
      `,
      loader: "js",
    }));
    builder.onLoad({ filter: /[\\/]src[\\/]main\.ts$/ }, async args => ({
      contents: (await readFile(args.path, "utf8")) + `
        export const mainFixture = { connection, subscriptions, start, clearSubscriptions };
      `,
      loader: "ts",
    }));
  },
};

await Promise.all([
  build({
    entryPoints: [fileURLToPath(new URL("../src/main.ts", import.meta.url))],
    outfile: path.join(temporary, "main.cjs"),
    platform: "node",
    format: "cjs",
    bundle: true,
    plugins: [electronPlugin],
  }),
  build({
    entryPoints: [fileURLToPath(new URL("../src/preload.ts", import.meta.url))],
    outfile: path.join(temporary, "preload.cjs"),
    platform: "node",
    format: "cjs",
    bundle: true,
    plugins: [electronPlugin],
  }),
  build({
    entryPoints: [fileURLToPath(new URL("../../web/src/platform/desktop-host.ts", import.meta.url))],
    outfile: path.join(temporary, "desktop-host.cjs"),
    platform: "node",
    format: "cjs",
    bundle: true,
  }),
]);

const require = createRequire(import.meta.url);
const { mainFixture } = require(path.join(temporary, "main.cjs"));
require(path.join(temporary, "preload.cjs"));
const { createDesktopHost, setDesktopConnection } = require(path.join(temporary, "desktop-host.cjs"));

await mainFixture.start();
const host = createDesktopHost(() => exposedApi);
const originalSubscribe = mainFixture.connection.subscribe.bind(mainFixture.connection);
const resultsListenerCount = () => ipcRendererBus.listenerCount("results:event");

let activeDrivers = [];

function installControllableSubscribe() {
  activeDrivers = [];
  mainFixture.connection.subscribe = (connectionId, listener) => {
    const driver = {
      connectionId,
      listener,
      stopped: 0,
      emit(event) { listener(event); },
    };
    activeDrivers.push(driver);
    return () => { driver.stopped += 1; };
  };
}

beforeEach(async () => {
  mainFixture.clearSubscriptions();
  await flushIpc();
  ipcRendererBus.removeAllListeners("connection:changed");
  ipcRendererBus.removeAllListeners("results:event");
  exposedApi.onConnectionChanged(setDesktopConnection);
  mainFixture.connection.subscribe = originalSubscribe;
  await mainFixture.connection.connect("existing", "http://127.0.0.1:49210", "secret");
  await flushIpc();
  installControllableSubscribe();
});

test("12 consecutive natural disconnects and reconnects keep subscription and listener counts exact", async () => {
  let received = [];
  let sub = host.subscribeResults(event => received.push(event));
  await flushIpc();
  assert.equal(mainFixture.subscriptions.size, 1);
  assert.equal(resultsListenerCount(), 1);
  activeDrivers.at(-1).emit({ type: "open" });
  await flushIpc();
  assert.deepEqual(received, [{ type: "open" }]);

  for (let cycle = 1; cycle <= 12; cycle += 1) {
    // Natural disconnect: waiting to reconnect -> (0, 0)
    activeDrivers.at(-1).emit({ type: "closed" });
    await flushIpc();
    assert.equal(mainFixture.subscriptions.size, 0, `cycle ${cycle} main size after natural close`);
    assert.equal(resultsListenerCount(), 0, `cycle ${cycle} preload listeners after natural close`);
    assert.equal(received.at(-1)?.type, "closed");

    // Reconnect -> (1, 1)
    received = [];
    sub = host.subscribeResults(event => received.push(event));
    await flushIpc();
    activeDrivers.at(-1).emit({ type: "open" });
    await flushIpc();
    assert.equal(mainFixture.subscriptions.size, 1, `cycle ${cycle} main size after reconnect`);
    assert.equal(resultsListenerCount(), 1, `cycle ${cycle} preload listeners after reconnect`);
    assert.deepEqual(received, [{ type: "open" }]);
  }

  // Component unmount -> (0, 0)
  sub.close();
  await flushIpc();
  assert.equal(mainFixture.subscriptions.size, 0);
  assert.equal(resultsListenerCount(), 0);
});

test("capacity rejection (>= 8) explicitly emits closed and releases the rejected preload listener", async () => {
  const subs = [];
  for (let i = 0; i < 8; i += 1) {
    subs.push(host.subscribeResults(() => {}));
  }
  await flushIpc();
  assert.equal(mainFixture.subscriptions.size, 8);
  assert.equal(resultsListenerCount(), 8);

  const rejectedEvents = [];
  host.subscribeResults(event => rejectedEvents.push(event));
  await flushIpc();
  assert.deepEqual(rejectedEvents, [{ type: "closed" }]);
  assert.equal(mainFixture.subscriptions.size, 8);
  assert.equal(resultsListenerCount(), 8);

  for (const sub of subs) sub.close();
  await flushIpc();
  assert.equal(mainFixture.subscriptions.size, 0);
  assert.equal(resultsListenerCount(), 0);
});

test("connectionId mismatch explicitly emits closed and frees preload listener", async () => {
  setDesktopConnection({ ...mainFixture.connection.info, id: "stale-connection-id" });
  const events = [];
  host.subscribeResults(event => events.push(event));
  await flushIpc();
  assert.deepEqual(events, [{ type: "closed" }]);
  assert.equal(mainFixture.subscriptions.size, 0);
  assert.equal(resultsListenerCount(), 0);
});

test("duplicate subscription ID deletes old entry first and ignores stale late callbacks", async () => {
  const received = [];
  const onEvent = (_ev, payload) => {
    if (payload.subscription === "dup-1") received.push(payload.event);
  };
  ipcRendererBus.on("results:event", onEvent);
  try {
    let deleteObservedBeforeStop = false;
    const drivers = [];
    mainFixture.connection.subscribe = (_cid, listener) => {
      const driver = { listener, stopped: 0 };
      drivers.push(driver);
      return () => {
        driver.stopped += 1;
        deleteObservedBeforeStop = !mainFixture.subscriptions.has("dup-1");
        // Emit synchronous closed from old stop to verify it is ignored.
        listener({ type: "closed" });
      };
    };

    const cid = mainFixture.connection.info.id;
    ipcMainBus.emit("results:subscribe", trustedEvent, { subscription: "dup-1", connectionId: cid });
    assert.equal(mainFixture.subscriptions.size, 1);

    // Re-subscribe with identical ID.
    ipcMainBus.emit("results:subscribe", trustedEvent, { subscription: "dup-1", connectionId: cid });
    assert.equal(deleteObservedBeforeStop, true);
    assert.equal(drivers[0].stopped, 1);
    assert.equal(mainFixture.subscriptions.size, 1);

    // Late async callbacks from old subscription are ignored and cannot remove the new entry.
    drivers[0].listener({ type: "message", data: "stale" });
    drivers[0].listener({ type: "closed" });
    await flushIpc();
    assert.equal(mainFixture.subscriptions.size, 1);
    assert.deepEqual(received, []);

    // Active replacement delivers events and cleans up on its own closed event.
    drivers[1].listener({ type: "message", data: "fresh" });
    drivers[1].listener({ type: "closed" });
    await flushIpc();
    assert.deepEqual(received, [{ type: "message", data: "fresh" }, { type: "closed" }]);
    assert.equal(mainFixture.subscriptions.size, 0);
  } finally {
    ipcRendererBus.removeListener("results:event", onEvent);
  }
});

test("synchronous closed during connection.subscribe leaves zero retained entries or listeners", async () => {
  mainFixture.connection.subscribe = (_cid, listener) => {
    listener({ type: "closed" });
    return () => {};
  };
  const events = [];
  host.subscribeResults(event => events.push(event));
  await flushIpc();
  assert.deepEqual(events, [{ type: "closed" }]);
  assert.equal(mainFixture.subscriptions.size, 0);
  assert.equal(resultsListenerCount(), 0);
});

test("connection identity switch and explicit disconnect release both main and preload cleanly", async () => {
  // 1. Connection identity switch (following real IPC order: clearSubscriptions closed -> connection:changed)
  const events1 = [];
  host.subscribeResults(event => events1.push(event));
  await flushIpc();
  assert.equal(mainFixture.subscriptions.size, 1);
  assert.equal(resultsListenerCount(), 1);

  await mainFixture.connection.connect("existing", "http://127.0.0.1:49211", "secret");
  await flushIpc();
  assert.equal(mainFixture.subscriptions.size, 0);
  assert.equal(resultsListenerCount(), 0);
  assert.deepEqual(events1, [{ type: "closed" }]);

  // 2. Explicit disconnect
  const events2 = [];
  host.subscribeResults(event => events2.push(event));
  await flushIpc();
  assert.equal(mainFixture.subscriptions.size, 1);
  assert.equal(resultsListenerCount(), 1);

  mainFixture.connection.disconnect();
  await flushIpc();
  assert.equal(mainFixture.subscriptions.size, 0);
  assert.equal(resultsListenerCount(), 0);
  assert.deepEqual(events2, [{ type: "closed" }]);
});

test("subscriptions attempted while server is stopping are rejected with closed without flipping status to failed", async () => {
  let subscribeCalls = 0;
  mainFixture.connection.subscribe = () => {
    subscribeCalls += 1;
    return () => {};
  };

  mainFixture.connection.stopping(true);
  mainFixture.clearSubscriptions();
  await flushIpc();
  assert.equal(mainFixture.connection.info.status, "stopping");
  assert.equal(mainFixture.subscriptions.size, 0);
  assert.equal(resultsListenerCount(), 0);

  const events = [];
  host.subscribeResults(event => events.push(event));
  await flushIpc();
  assert.deepEqual(events, [{ type: "closed" }]);
  assert.equal(subscribeCalls, 0);
  assert.equal(mainFixture.subscriptions.size, 0);
  assert.equal(resultsListenerCount(), 0);
  assert.equal(mainFixture.connection.info.status, "stopping");
});
