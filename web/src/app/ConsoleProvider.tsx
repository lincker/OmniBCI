/** Shared workbench controller context eliminating multi-layer prop drilling. */
import { createContext, useContext, type ReactNode } from "react";
import type { EngineStatus } from "../api/client";
import type { SessionRunnerController } from "../features/session/useSessionRunner";
import type { AcquisitionController } from "../hooks/useAcquisition";
import type { CurrentConfigurationController } from "../hooks/useCurrentConfiguration";
import type { ProjectedStatusController } from "../hooks/usePoll";
import type { ResultsFeed } from "../hooks/useResultsFeed";
import type { RuntimeConfiguration } from "../hooks/useRuntimeConfiguration";
import type { RuntimeControls } from "../hooks/useRuntimeControls";

export interface ConsoleContextValue {
  connected: boolean;
  engine: ProjectedStatusController<EngineStatus>;
  runtime: RuntimeConfiguration;
  current: CurrentConfigurationController;
  acquisition: AcquisitionController;
  runtimeControls: RuntimeControls;
  feed: ResultsFeed;
  runner?: SessionRunnerController;
}

const ConsoleContext = createContext<ConsoleContextValue | null>(null);

export function ConsoleProvider({
  value,
  children,
}: {
  value: ConsoleContextValue;
  children: ReactNode;
}) {
  return <ConsoleContext.Provider value={value}>{children}</ConsoleContext.Provider>;
}

export function useConsole(): ConsoleContextValue {
  const context = useContext(ConsoleContext);
  if (!context) throw new Error("useConsole must be used within ConsoleProvider.");
  return context;
}
