/** Browser host adapter: same-origin HTTP/WebSocket with HttpOnly session cookies. */
import {
  AuthenticationRequired,
  browserSessionReady,
  invalidateBrowserSession,
  verifyBrowserSession,
} from "../api/browser-session";
import type { PlatformHost, ResultsEvent, ResultsSubscription } from "./contracts";
import { executeGuardedFetch } from "./request-guard";

export function createBrowserHost(): PlatformHost {
  let unloadHandler: ((event: BeforeUnloadEvent) => void) | null = null;

  const detachBeforeUnload = () => {
    if (unloadHandler && typeof window !== "undefined") {
      window.removeEventListener?.("beforeunload", unloadHandler);
    }
    unloadHandler = null;
  };

  return {
    kind: "browser",

    fetchApi<T>(
      path: string,
      options: RequestInit,
      consume: (response: Response) => Promise<T>,
    ): Promise<T> {
      if (!path.startsWith("/api/v1/") || path.includes("\\")) {
        return Promise.reject(new Error("Invalid API path."));
      }
      if (!browserSessionReady()) {
        return Promise.reject(new Error("Server connection is unavailable. Reconnect before sending commands."));
      }
      const headers = new Headers(options.headers);
      return executeGuardedFetch(path, path, options, headers, consume, {
        isBypassError: (cause) => cause instanceof AuthenticationRequired,
        onUnauthorized: () => {
          invalidateBrowserSession();
          throw new AuthenticationRequired();
        },
      });
    },

    subscribeResults(listener: (event: ResultsEvent) => void): ResultsSubscription {
      let closed = false;
      let socket: WebSocket | undefined;
      void verifyBrowserSession().then((valid) => {
        if (closed) return;
        if (!valid) {
          listener({ type: "closed" });
          return;
        }
        const protocol = location.protocol === "https:" ? "wss" : "ws";
        socket = new WebSocket(`${protocol}://${location.host}/api/v1/ws/results`);
        socket.onopen = () => { if (!closed) listener({ type: "open" }); };
        socket.onmessage = (event) => { if (!closed) listener({ type: "message", data: String(event.data) }); };
        socket.onclose = () => {
          if (!closed) {
            void verifyBrowserSession().then(() => {
              if (!closed) listener({ type: "closed" });
            });
          }
        };
        socket.onerror = () => { if (!closed) listener({ type: "error" }); };
      });
      return {
        close: () => {
          if (closed) return;
          closed = true;
          socket?.close();
          listener({ type: "closed" });
        },
      };
    },

    canPickRecordingFile: () => false,
    pickRecordingFile: async () => null,

    setDirtyState(dirty: boolean) {
      if (!dirty) {
        detachBeforeUnload();
        return;
      }
      if (!unloadHandler && typeof window !== "undefined" && typeof window.addEventListener === "function") {
        unloadHandler = (event: BeforeUnloadEvent) => {
          event.preventDefault();
          event.returnValue = "";
        };
        window.addEventListener("beforeunload", unloadHandler);
      }
    },

    setLanguage: () => {},
  };
}
