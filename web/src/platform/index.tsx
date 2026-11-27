/** Platform host composition root and React context. */
import { createContext, useContext, type ReactNode } from "react";
import { createBrowserHost } from "./browser-host";
import { createDesktopHost, desktopBridge } from "./desktop-host";
import type { PlatformHost } from "./contracts";

export * from "./contracts";
export { createBrowserHost } from "./browser-host";
export {
  abortPendingRequests,
  createDesktopHost,
  currentConnection,
  desktopBridge,
  setDesktopConnection,
  trackRequest,
} from "./desktop-host";

const defaultBrowserHost = createBrowserHost();
const defaultDesktopHost = createDesktopHost();
let pinnedHost: PlatformHost | null = null;

export function setPlatformHost(host: PlatformHost | null): void {
  pinnedHost = host;
}

export function getPlatformHost(): PlatformHost {
  if (pinnedHost) return pinnedHost;
  return desktopBridge() ? defaultDesktopHost : defaultBrowserHost;
}

const PlatformContext = createContext<PlatformHost | null>(null);

export function PlatformProvider({
  host,
  children,
}: {
  host?: PlatformHost;
  children: ReactNode;
}) {
  return (
    <PlatformContext.Provider value={host ?? getPlatformHost()}>
      {children}
    </PlatformContext.Provider>
  );
}

export function usePlatformHost(): PlatformHost {
  const context = useContext(PlatformContext);
  return context && typeof (context as PlatformHost).fetchApi === "function"
    ? context
    : getPlatformHost();
}
