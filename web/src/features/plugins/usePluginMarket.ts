/** Focused reducer-backed state controller for PluginMarket inventory, catalog, and version-profile actions. */
import { useCallback, useEffect, useReducer, useRef } from "react";
import { ApiError, errorMessage } from "../../api/client";
import {
  pluginConfigApi,
  type ConfigurationModule,
  type PluginProfile,
} from "../../api/plugin-config";
import {
  pluginMarketApi as api,
  type InstalledPackage,
  type MarketPackage,
  type ProfileVersionProposal,
  type ProfileVersionRequest,
} from "../../api/plugin-market";
import type { TranslationKey, TranslationParams } from "../../i18n";

export type MarketTab = "installed" | "repository" | "guide";

export type VersionDraft = {
  target: InstalledPackage;
  sourceId: string;
  name: string;
  custom: boolean;
  parameters: string;
  proposal: ProfileVersionProposal | null;
};

export type MarketError =
  | { kind: "key"; key: TranslationKey }
  | { kind: "message"; message: string };

type PendingAction = { key: TranslationKey; params?: TranslationParams };

class LocalizedMarketError extends Error {
  readonly key: TranslationKey;
  constructor(key: TranslationKey) {
    super(key);
    this.name = "LocalizedMarketError";
    this.key = key;
  }
}

export interface PluginMarketState {
  tab: MarketTab;
  domain: ConfigurationModule | "all";
  queries: { installed: string; repository: string };
  installed: InstalledPackage[];
  catalog: MarketPackage[];
  profiles: PluginProfile[];
  loading: boolean;
  catalogLoading: boolean;
  catalogLoaded: boolean;
  inventoryError: string;
  repositoryError: string;
  repositoryDisabled: boolean;
  pending: PendingAction | null;
  error: MarketError | null;
  notice: TranslationKey | "";
  draft: VersionDraft | null;
  dialog: InstalledPackage | null;
}

type PluginMarketAction =
  | { type: "setTab"; tab: MarketTab }
  | { type: "setDomain"; domain: ConfigurationModule | "all" }
  | { type: "setQuery"; tab: "installed" | "repository"; value: string }
  | { type: "inventoryStart" }
  | { type: "inventoryLoaded"; installed: InstalledPackage[]; profiles: PluginProfile[] }
  | { type: "inventoryFailed"; error: string }
  | { type: "catalogStart" }
  | { type: "catalogLoaded"; catalog: MarketPackage[] }
  | { type: "catalogFailed"; error: string; disabled: boolean }
  | { type: "actionStart"; pending: PendingAction; clearNotice?: boolean }
  | { type: "actionNotice"; notice: TranslationKey }
  | { type: "actionError"; error: MarketError }
  | { type: "actionEnd" }
  | { type: "openDraft"; draft: VersionDraft }
  | { type: "updateDraft"; values: Partial<VersionDraft> }
  | { type: "setDraftProposal"; expectedDraft: VersionDraft; proposal: ProfileVersionProposal }
  | { type: "closeDraft" }
  | { type: "setDialog"; dialog: InstalledPackage | null };

const INITIAL_MARKET_STATE: PluginMarketState = {
  tab: "installed",
  domain: "all",
  queries: { installed: "", repository: "" },
  installed: [],
  catalog: [],
  profiles: [],
  loading: true,
  catalogLoading: false,
  catalogLoaded: false,
  inventoryError: "",
  repositoryError: "",
  repositoryDisabled: false,
  pending: null,
  error: null,
  notice: "",
  draft: null,
  dialog: null,
};

function draftMatches(current: VersionDraft | null, expected: VersionDraft): boolean {
  return Boolean(
    current
    && current.target.package_id === expected.target.package_id
    && current.target.version === expected.target.version
    && current.sourceId === expected.sourceId
    && current.name === expected.name
    && current.custom === expected.custom
    && current.parameters === expected.parameters,
  );
}

function reconcileDraft(
  draft: VersionDraft | null,
  installed: InstalledPackage[],
  profiles: PluginProfile[],
): VersionDraft | null {
  if (!draft) return null;
  const target = installed.find((item) =>
    item.package_id === draft.target.package_id && item.version === draft.target.version);
  if (!target || Boolean(target.error)) return null;
  const source = profiles.find((profile) => profile.profile_id === draft.sourceId);
  if (!source) return null;
  const proposal = draft.proposal
    && target.enabled === draft.proposal.target_enabled
    && source.revision === draft.proposal.source_revision
    ? draft.proposal
    : null;
  return { ...draft, target, proposal };
}

function pluginMarketReducer(state: PluginMarketState, action: PluginMarketAction): PluginMarketState {
  switch (action.type) {
    case "setTab":
      return { ...state, tab: action.tab };
    case "setDomain":
      return { ...state, domain: action.domain };
    case "setQuery":
      return { ...state, queries: { ...state.queries, [action.tab]: action.value } };
    case "inventoryStart":
      return { ...state, loading: true };
    case "inventoryLoaded":
      return {
        ...state,
        installed: action.installed,
        profiles: action.profiles,
        draft: reconcileDraft(state.draft, action.installed, action.profiles),
        inventoryError: "",
        loading: false,
      };
    case "inventoryFailed":
      return { ...state, inventoryError: action.error, loading: false };
    case "catalogStart":
      return { ...state, catalogLoading: true, repositoryError: "", repositoryDisabled: false };
    case "catalogLoaded":
      return { ...state, catalog: action.catalog, catalogLoading: false, catalogLoaded: true };
    case "catalogFailed":
      return {
        ...state,
        catalog: [],
        repositoryError: action.error,
        repositoryDisabled: action.disabled,
        catalogLoading: false,
        catalogLoaded: true,
      };
    case "actionStart":
      return {
        ...state,
        pending: action.pending,
        error: null,
        notice: action.clearNotice === false ? state.notice : "",
      };
    case "actionNotice":
      return { ...state, notice: action.notice };
    case "actionError":
      return { ...state, error: action.error };
    case "actionEnd":
      return { ...state, pending: null };
    case "openDraft":
      return { ...state, draft: action.draft, error: null, notice: "" };
    case "updateDraft":
      return state.draft ? { ...state, draft: { ...state.draft, ...action.values, proposal: null } } : state;
    case "setDraftProposal":
      return draftMatches(state.draft, action.expectedDraft)
        ? { ...state, draft: reconcileDraft({ ...state.draft!, proposal: action.proposal }, state.installed, state.profiles) }
        : state;
    case "closeDraft":
      return { ...state, draft: null };
    case "setDialog":
      return { ...state, dialog: action.dialog };
  }
}

export function packageIdentity(item: { package_id: string; version: string }): string {
  return `${item.package_id}@${item.version}`;
}

function toMarketError(cause: unknown): MarketError {
  if (cause instanceof LocalizedMarketError) {
    return { kind: "key", key: cause.key };
  }
  return { kind: "message", message: errorMessage(cause) };
}

export function usePluginMarket({
  runtimeBusy = false,
  onBusyChange,
  onDirtyChange,
}: {
  runtimeBusy?: boolean;
  onBusyChange?: (busy: boolean) => void;
  onDirtyChange?: (dirty: boolean) => void;
}) {
  const [state, dispatch] = useReducer(pluginMarketReducer, INITIAL_MARKET_STATE);
  const alive = useRef(true);
  const pendingRef = useRef(false);
  const inventorySeq = useRef(0);
  const catalogSeq = useRef(0);
  const locked = state.pending !== null || runtimeBusy;
  const unavailable = locked || state.loading || state.inventoryError !== "";
  const searchTab: "installed" | "repository" = state.tab === "repository" ? "repository" : "installed";
  const query = state.queries[searchTab];

  useEffect(() => {
    alive.current = true;
    return () => { alive.current = false; };
  }, []);
  useEffect(() => { onBusyChange?.(state.pending !== null); }, [state.pending, onBusyChange]);
  useEffect(() => { onDirtyChange?.(state.draft !== null); }, [state.draft, onDirtyChange]);
  useEffect(() => () => { onBusyChange?.(false); onDirtyChange?.(false); }, [onBusyChange, onDirtyChange]);

  const reload = useCallback(async () => {
    const seq = ++inventorySeq.current;
    dispatch({ type: "inventoryStart" });
    try {
      const [packages, saved] = await Promise.all([api.installed(), pluginConfigApi.profiles()]);
      if (alive.current && seq === inventorySeq.current) {
        dispatch({ type: "inventoryLoaded", installed: packages, profiles: saved });
      }
    } catch (cause) {
      if (alive.current && seq === inventorySeq.current) {
        dispatch({ type: "inventoryFailed", error: errorMessage(cause) });
      }
    }
  }, []);

  const loadCatalog = useCallback(async () => {
    const seq = ++catalogSeq.current;
    dispatch({ type: "catalogStart" });
    try {
      const packages = await api.catalog();
      if (alive.current && seq === catalogSeq.current) {
        dispatch({ type: "catalogLoaded", catalog: packages });
      }
    } catch (cause) {
      if (alive.current && seq === catalogSeq.current) {
        dispatch({
          type: "catalogFailed",
          error: errorMessage(cause),
          disabled: cause instanceof ApiError && cause.status === 503,
        });
      }
    }
  }, []);

  useEffect(() => { void reload(); }, [reload]);
  useEffect(() => {
    if (state.tab === "repository" && !state.catalogLoaded && !state.catalogLoading) {
      void loadCatalog();
    }
  }, [state.tab, state.catalogLoaded, state.catalogLoading, loadCatalog]);

  const run = async (
    label: TranslationKey,
    action: () => Promise<unknown>,
    success: TranslationKey,
    params?: TranslationParams,
  ): Promise<boolean> => {
    if (locked || pendingRef.current) return false;
    pendingRef.current = true;
    dispatch({ type: "actionStart", pending: { key: label, params } });
    try {
      await action();
      await reload();
      if (alive.current) dispatch({ type: "actionNotice", notice: success });
      return true;
    } catch (cause) {
      if (alive.current) {
        dispatch({ type: "actionError", error: toMarketError(cause) });
        await reload();
      }
      return false;
    } finally {
      pendingRef.current = false;
      if (alive.current) dispatch({ type: "actionEnd" });
    }
  };

  const sourcesFor = (target: InstalledPackage) => state.profiles.filter((profile) =>
    profile.selection.package_id === target.package_id
    && profile.selection.version !== target.version
    && target.contributions.some((item) => item.kind === profile.kind
      && item.selection.contribution_id === profile.selection.contribution_id));

  const openVersion = (target: InstalledPackage, source = sourcesFor(target)[0]) => {
    if (!source) return;
    dispatch({
      type: "openDraft",
      draft: {
        target,
        sourceId: source.profile_id,
        name: `${source.name} ${target.version}`.slice(0, 64),
        custom: false,
        parameters: JSON.stringify(source.parameters, null, 2),
        proposal: null,
      },
    });
  };

  const updateDraft = (values: Partial<VersionDraft>) => dispatch({ type: "updateDraft", values });
  const closeDraft = () => dispatch({ type: "closeDraft" });
  const setDialog = (dialog: InstalledPackage | null) => dispatch({ type: "setDialog", dialog });
  const setTab = (tab: MarketTab) => dispatch({ type: "setTab", tab });
  const setDomain = (domain: ConfigurationModule | "all") => dispatch({ type: "setDomain", domain });
  const setQuery = (value: string) => dispatch({ type: "setQuery", tab: searchTab, value });

  const requestFor = (value: VersionDraft): ProfileVersionRequest => {
    let parameters: unknown;
    if (value.custom) {
      try {
        parameters = JSON.parse(value.parameters);
      } catch {
        throw new LocalizedMarketError("market.parametersError");
      }
      if (parameters === null || typeof parameters !== "object" || Array.isArray(parameters)) {
        throw new LocalizedMarketError("market.parametersError");
      }
    }
    return {
      source_profile_id: value.sourceId,
      target_version: value.target.version,
      name: value.name,
      ...(value.custom ? { parameters: parameters as Record<string, unknown> } : {}),
    };
  };

  const preview = async () => {
    if (!state.draft || locked || pendingRef.current) return;
    const targetDraft = state.draft;
    pendingRef.current = true;
    dispatch({ type: "actionStart", pending: { key: "market.checking" }, clearNotice: false });
    try {
      const proposal = await api.propose(requestFor(targetDraft));
      if (alive.current) dispatch({ type: "setDraftProposal", expectedDraft: targetDraft, proposal });
    } catch (cause) {
      if (alive.current) dispatch({ type: "actionError", error: toMarketError(cause) });
    } finally {
      pendingRef.current = false;
      if (alive.current) dispatch({ type: "actionEnd" });
    }
  };

  const saveVersion = async () => {
    if (!state.draft?.proposal) return;
    const currentDraft = state.draft;
    const proposal = currentDraft.proposal!;
    const saved = await run(
      "market.creating",
      () => api.createVersionProfile({
        ...requestFor(currentDraft),
        expected_source_revision: proposal.source_revision,
      }),
      "market.created",
    );
    if (saved && alive.current) closeDraft();
  };

  return {
    state,
    query,
    locked,
    unavailable,
    reload,
    loadCatalog,
    run,
    sourcesFor,
    openVersion,
    updateDraft,
    closeDraft,
    setDialog,
    setTab,
    setDomain,
    setQuery,
    preview,
    saveVersion,
  };
}
