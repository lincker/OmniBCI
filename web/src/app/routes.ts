/** Hash route mapping with backward-compatible redirects for legacy bookmarks. */
import type { ConfigurationModule } from "../api/plugin-config";

export type WorkspaceSpace = "session" | "results" | "plugins" | "settings";
export type SettingsPageId = "general" | "logs";

export interface RouteState {
  space: WorkspaceSpace;
  drawer: ConfigurationModule | null;
  settingsPage: SettingsPageId;
}

const MODULE_HASHES: readonly ConfigurationModule[] = [
  "acquisition",
  "processing",
  "stimulation",
  "actuation",
];

export function parseHashRoute(rawHash: string): RouteState {
  const hash = rawHash.replace(/^#/, "").trim().toLowerCase();
  if ((MODULE_HASHES as readonly string[]).includes(hash)) {
    return { space: "session", drawer: hash as ConfigurationModule, settingsPage: "general" };
  }
  if (hash === "results") {
    return { space: "results", drawer: null, settingsPage: "general" };
  }
  if (hash === "plugins") {
    return { space: "plugins", drawer: null, settingsPage: "general" };
  }
  if (hash === "settings" || hash === "general") {
    return { space: "settings", drawer: null, settingsPage: "general" };
  }
  if (hash === "logs") {
    return { space: "settings", drawer: null, settingsPage: "logs" };
  }
  return { space: "session", drawer: null, settingsPage: "general" };
}

export function formatHashRoute(route: RouteState): string {
  if (route.space === "session") {
    return route.drawer ? `#${route.drawer}` : "#session";
  }
  if (route.space === "settings") {
    return route.settingsPage === "logs" ? "#logs" : "#general";
  }
  return `#${route.space}`;
}
