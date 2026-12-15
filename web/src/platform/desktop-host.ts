/** Electron desktop host adapter: main-process proxy, IPC stream, and native dialogs. */
import type { ConnectionInfo, DesktopApi, PlatformHost, ResultsEvent, ResultsSubscription } from "./contracts";
import { abortPendingRequests, executeGuardedFetch, trackRequest } from "./request-guard";

export { abortPendingRequests, trackRequest };

export const desktopBridge = (): DesktopApi | undefined =>
  typeof window === "undefined" ? undefined : window.omnibciDesktop;

let connection: ConnectionInfo | null = null;

export function currentConnection(): ConnectionInfo | null {
  return connection;
}

/** Invalidate old requests before React mounts the next server's workspace. */
export function setDesktopConnection(next: ConnectionInfo): void {
  if (connection?.id !== next.id || (connection?.status === "ready" && next.status !== "ready")) {
    abortPendingRequests();
  }
  connection = next;
}

export function createDesktopHost(getBridge: () => DesktopApi | undefined = desktopBridge): PlatformHost {
  return {
    kind: "desktop",

    fetchApi<T>(
      path: string,
      options: RequestInit,
      consume: (response: Response) => Promise<T>,
    ): Promise<T> {
      if (!path.startsWith("/api/v1/") || path.includes("\\")) {
        return Promise.reject(new Error("Invalid API path."));
      }
      const owner = currentConnection();
      if (!owner?.id || owner.status !== "ready") {
        return Promise.reject(new Error("Server connection is unavailable. Reconnect before sending commands."));
      }
      const headers = new Headers(options.headers);
      headers.set("X-OmniBCI-Connection-Id", owner.id);
      return executeGuardedFetch(`app://omnibci${path}`, path, options, headers, consume, {
        verifyAfterConsume: () => currentConnection()?.id === owner.id,
      });
    },

    subscribeResults(listener: (event: ResultsEvent) => void): ResultsSubscription {
      const bridge = getBridge();
      const owner = currentConnection()?.id;
      if (!bridge || !owner) throw new Error("No server connection selected.");
      let closed = false;
      let unsubscribed = false;
      let unsubscribe: (() => void) | undefined;
      const release = () => {
        if (unsubscribed || !unsubscribe) return;
        unsubscribed = true;
        unsubscribe();
      };
      unsubscribe = bridge.subscribeResults(owner, (event) => {
        if (closed) return;
        if (event.type === "closed") {
          closed = true;
          release();
          if (currentConnection()?.id === owner) listener(event);
          return;
        }
        if (currentConnection()?.id === owner) listener(event);
      });
      if (closed) release();
      return {
        close: () => {
          if (closed) return;
          closed = true;
          release();
          listener({ type: "closed" });
        },
      };
    },

    canPickRecordingFile: () => Boolean(getBridge() && currentConnection()?.canChooseRecordingFile),

    async pickRecordingFile(): Promise<string | null> {
      const bridge = getBridge();
      const owner = currentConnection()?.id;
      if (!bridge || !owner) return null;
      const path = await bridge.chooseRecordingFile();
      return path !== null && currentConnection()?.id === owner ? path : null;
    },

    setDirtyState(dirty: boolean) {
      getBridge()?.setEditorState?.({ dirty });
    },

    setLanguage(language) {
      getBridge()?.setLanguage?.(language);
    },

    openNativeLogs() {
      const bridge = getBridge();
      return bridge ? bridge.openLogs() : Promise.resolve();
    },
  };
}
