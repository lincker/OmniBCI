/** Shared host capability contracts between @omnibci/web and omnibci-desktop. */

export type HostLanguage = "en" | "zh";

export interface ConnectionInfo {
  id: string;
  kind: "owned" | "existing" | null;
  status: "disconnected" | "connecting" | "ready" | "stopping" | "failed";
  url?: string;
  error?: string;
  canChooseRecordingFile?: boolean;
}

export type ConnectionTarget =
  | { kind: "owned" }
  | { kind: "existing"; url: string; token: string };

export type ResultsEvent = {
  type: "open" | "message" | "closed" | "error";
  data?: string;
};

/** Complete Electron preload capability surface; credentials are never exposed. */
export interface DesktopApi {
  getConnection(): Promise<ConnectionInfo>;
  connect(target: ConnectionTarget): Promise<ConnectionInfo>;
  disconnect(): Promise<void>;
  onConnectionChanged(listener: (state: ConnectionInfo) => void): () => void;
  subscribeResults(connectionId: string, listener: (event: ResultsEvent) => void): () => void;
  chooseRecordingFile(): Promise<string | null>;
  setEditorState(state: { dirty: boolean }): void;
  setLanguage(language: HostLanguage): void;
  openLogs(): Promise<void>;
}

export interface ResultsSubscription {
  close: () => void;
}

/** Platform-agnostic host boundary consumed by the shared workbench. */
export interface PlatformHost {
  readonly kind: "browser" | "desktop";
  fetchApi<T>(
    path: string,
    options: RequestInit,
    consume: (response: Response) => Promise<T>,
  ): Promise<T>;
  subscribeResults(listener: (event: ResultsEvent) => void): ResultsSubscription;
  canPickRecordingFile(): boolean;
  pickRecordingFile(): Promise<string | null>;
  setDirtyState(dirty: boolean): void;
  setLanguage(language: HostLanguage): void;
  openNativeLogs?(): Promise<void>;
}

declare global {
  interface Window {
    omnibciDesktop?: DesktopApi;
  }
}
