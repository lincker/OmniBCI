import { useState, useEffect, useCallback, useRef, type ReactNode } from "react";
import { api } from "./api/client";
import { configurationModules, type ConfigurationModule } from "./api/plugin-config";
import { ConsoleProvider } from "./app/ConsoleProvider";
import { formatHashRoute, parseHashRoute, type RouteState, type SettingsPageId, type WorkspaceSpace } from "./app/routes";
import { StatusBar } from "./app/StatusBar";
import { TopBar } from "./app/TopBar";
import {
  renderActivityRail,
  renderInterfacePreferences,
  renderSettingsNavigation,
  SessionFailureBanner,
  type Appearance,
} from "./app/WorkspaceChrome";
import { usePoll } from "./hooks/usePoll";
import { useAcquisition } from "./hooks/useAcquisition";
import { useResultsFeed } from "./hooks/useResultsFeed";
import { useRuntimeConfiguration } from "./hooks/useRuntimeConfiguration";
import { useRuntimeControls } from "./hooks/useRuntimeControls";
import { useCurrentConfiguration } from "./hooks/useCurrentConfiguration";
import { RuntimeConfigurationStatus, RuntimeConfigurationReview } from "./RuntimeConfiguration";
import { ConfigCard } from "./ConfigCard";
import { ServerLogs } from "./ServerLogs";
import { PluginMarket } from "./PluginMarket";
import { ConfigDialog } from "./ConfigDialog";
import { SessionPage } from "./features/session/SessionPage";
import { useSessionRunner } from "./features/session/useSessionRunner";
import { ResultsPage } from "./features/results/ResultsPage";
import { usePlatformHost } from "./platform";
import { useI18n } from "./i18n";
import "./styles.css";

function readInitialRoute(): RouteState {
  const hash = typeof window === "undefined" ? "" : window.location?.hash ?? "";
  return parseHashRoute(hash);
}

export default function App({
  connected = true,
  onEditorStateChange,
  children,
}: {
  connected?: boolean;
  onEditorStateChange?: (state: { dirty: boolean }) => void;
  children?: ReactNode;
} = {}) {
  const { language, setLanguage, t } = useI18n();
  const [route, setRoute] = useState<RouteState>(readInitialRoute);
  const [drawerSlot, setDrawerSlot] = useState<string | null>(null);
  const [dirty, setDirty] = useState(false);
  const [busy, setBusy] = useState(false);
  const [pendingRoute, setPendingRoute] = useState<RouteState | null>(null);
  const [appearance, setAppearance] = useState<Appearance>(() => {
    try {
      const value = localStorage.getItem("omnibci-appearance");
      return value === "light" || value === "dark" ? value : "system";
    } catch { return "system"; }
  });

  const main = useRef<HTMLElement>(null);
  const currentHash = formatHashRoute(route);
  const pageKey = `${route.space}:${route.settingsPage}`;
  const previousPageKey = useRef(pageKey);
  const wasConnected = useRef(connected);
  const focusEditor = () => {
    const heading = main.current?.querySelector<HTMLElement>(".settings-editor h1, .runtime-content h1, .session-page h1");
    if (heading) { heading.setAttribute("tabindex", "-1"); heading.focus(); }
    else main.current?.focus();
  };

  const host = usePlatformHost();
  const feed = useResultsFeed(connected || host.kind === "desktop");
  const engine = usePoll(api.engineStatus);
  const runtime = useRuntimeConfiguration();
  const current = useCurrentConfiguration(runtime.status?.accepted, runtime.completedRestorations);
  const acquisition = useAcquisition(runtime, engine.refresh, current);
  const runtimeControls = useRuntimeControls(runtime, current, acquisition, engine, feed.stimulationStatus);
  const consoleValue = { connected, engine, runtime, current, acquisition, runtimeControls, feed };
  const runner = useSessionRunner(consoleValue);

  useEffect(() => {
    if (connected && !wasConnected.current) {
      void engine.refresh();
      void runtime.refresh();
      for (const mod of configurationModules) void current.reload(mod);
    }
    wasConnected.current = connected;
  }, [connected, engine.refresh, runtime.refresh, current.reload]);

  const spaceLabel =
    route.space === "session" ? "app.session"
      : route.space === "results" ? "app.results"
        : route.space === "plugins" ? "app.plugins" : "app.settings";

  useEffect(() => {
    if (typeof document !== "undefined" && document.documentElement?.style) {
      document.documentElement.style.colorScheme = appearance === "system" ? "light dark" : appearance;
    }
    try { localStorage.setItem("omnibci-appearance", appearance); } catch { /* Storage may be disabled. */ }
  }, [appearance]);

  useEffect(() => {
    if (typeof window !== "undefined") window.history?.replaceState?.(null, "", currentHash);
    if (previousPageKey.current !== pageKey) { previousPageKey.current = pageKey; focusEditor(); }
  }, [currentHash, pageKey]);

  useEffect(() => {
    if (host.kind === "desktop") return;
    host.setDirtyState(dirty || current.dirty || busy || runtimeControls.busy || runtime.inProgress);
    return () => host.setDirtyState(false);
  }, [host, dirty, current.dirty, busy, runtimeControls.busy, runtime.inProgress]);

  useEffect(() => {
    const editorDirty = dirty || current.dirty;
    if (host.kind === "desktop") host.setDirtyState(editorDirty);
    onEditorStateChange?.({ dirty: editorDirty });
  }, [host, dirty, current.dirty, onEditorStateChange]);

  const applyRoute = useCallback((next: RouteState) => {
    if (formatHashRoute(next) === currentHash) return;
    if (dirty) { setPendingRoute(next); return; }
    setDirty(false);
    setRoute(next);
  }, [currentHash, dirty]);

  const navigateSpace = useCallback((space: WorkspaceSpace, settingsPage: SettingsPageId = "general") => {
    setDrawerSlot(null);
    applyRoute({ space, drawer: null, settingsPage });
  }, [applyRoute]);

  const openModuleDrawer = useCallback((module: ConfigurationModule, slot?: string) => {
    setDrawerSlot(slot ?? null);
    applyRoute({ space: "session", drawer: module, settingsPage: route.settingsPage });
  }, [applyRoute, route.settingsPage]);

  useEffect(() => {
    if (typeof window === "undefined" || !window.addEventListener) return;
    const onHashChange = () => {
      const next = readInitialRoute();
      window.history?.replaceState?.(null, "", currentHash);
      applyRoute(next);
    };
    window.addEventListener("hashchange", onHashChange);
    return () => window.removeEventListener("hashchange", onHashChange);
  }, [currentHash, applyRoute]);

  const settingsNav = renderSettingsNavigation(t, route.settingsPage, (page) => navigateSpace("settings", page));
  const preferences = renderInterfacePreferences(t, language, setLanguage, appearance, setAppearance);

  return (
    <div
      className="workbench"
      onKeyDown={(event) => {
        if (event.defaultPrevented || (event.target as HTMLElement).closest?.("dialog")) return;
        if ((event.ctrlKey || event.metaKey) && event.key === ",") { event.preventDefault(); navigateSpace("settings", "general"); }
      }}
    >
      <a className="skip-link" href="#editor-content" onClick={(e) => { e.preventDefault(); focusEditor(); }}>{t("app.skipToEditor")}</a>
      <TopBar connected={connected} spaceLabel={spaceLabel} consoleCtx={consoleValue} runner={runner} onConfigureModule={openModuleDrawer}>
        {children}
      </TopBar>

      <ConsoleProvider value={consoleValue}>
        <div className="workbench-body">
          {renderActivityRail(t, route.space, navigateSpace)}
          <main className="editor-workspace" ref={main} id="editor-content" tabIndex={-1}>
            <RuntimeConfigurationStatus runtime={runtime} />
            <fieldset className="desktop-control-guard" disabled={!connected}>
              <div className="editor-viewport">
                {route.space === "session" ? (
                  <SessionPage
                    activeDrawer={route.drawer}
                    drawerSlot={drawerSlot}
                    banner={<SessionFailureBanner runner={runner} />}
                    onOpenModule={openModuleDrawer}
                    onCloseDrawer={() => applyRoute({ ...route, drawer: null })}
                    onResults={() => navigateSpace("results")}
                  />
                ) : route.space === "plugins" ? (
                  <PluginMarket runtimeBusy={runtime.blocked} onBusyChange={setBusy} onDirtyChange={setDirty} onOpenSetup={() => openModuleDrawer("acquisition")} />
                ) : route.space === "results" ? (
                  <ResultsPage onOpenSession={() => navigateSpace("session")} />
                ) : route.settingsPage === "logs" ? (
                  <ServerLogs navigation={settingsNav} />
                ) : (
                  <ConfigCard navigation={settingsNav} preferences={preferences} onDirtyChange={setDirty} onBusyChange={setBusy} runtime={runtime} />
                )}
              </div>
            </fieldset>
          </main>
        </div>
      </ConsoleProvider>

      <StatusBar feed={feed} engine={engine} acquisition={acquisition} busy={busy} dirty={dirty} spaceLabel={spaceLabel} />
      {connected && pendingRoute && (
        <ConfigDialog
          title={t("app.unsaved")}
          message={t("app.discardQuestion")}
          confirmLabel={t("app.discard")}
          cancelLabel={t("app.keepEditing")}
          onCancel={() => setPendingRoute(null)}
          onConfirm={() => { setDirty(false); setRoute(pendingRoute); setPendingRoute(null); }}
        />
      )}
      <RuntimeConfigurationReview runtime={runtime} />
    </div>
  );
}
