/** Managed package lifecycle, signed repository browsing, and checked profile copies. */
import { useRef } from "react";
import { useI18n, type TranslationKey } from "../../i18n";
import { configurationModules, type ConfigurationModule } from "../../api/plugin-config";
import { pluginMarketApi as api, type InstalledPackage, type MarketPackage } from "../../api/plugin-market";
import { ConfigDialog } from "../../shared/ui/ConfigDialog";
import { DecoderDeveloperGuide } from "./DecoderDeveloperGuide";
import { WorkbenchIcon as Icon } from "../../shared/ui/WorkbenchIcon";
import { packageIdentity, usePluginMarket } from "./usePluginMarket";
import "./PluginMarket.css";

const KIND_KEYS: Record<string, TranslationKey> = {
  acquisition: "market.kind.acquisition",
  decoder: "market.kind.decoder",
  epoch_detector: "market.kind.epoch_detector",
  filter: "market.kind.filter",
  paradigm: "market.kind.paradigm",
  trigger: "market.kind.trigger",
  effector: "market.kind.effector",
};

const MODULE_FOR_KIND: Record<string, ConfigurationModule> = {
  acquisition: "acquisition",
  decoder: "processing",
  epoch_detector: "processing",
  filter: "processing",
  paradigm: "stimulation",
  trigger: "stimulation",
  effector: "actuation",
};

export function PluginMarket({ runtimeBusy = false, onBusyChange, onDirtyChange, onOpenSetup }: {
  runtimeBusy?: boolean;
  onBusyChange?: (busy: boolean) => void;
  onDirtyChange?: (dirty: boolean) => void;
  onOpenSetup?: () => void;
}) {
  const { t } = useI18n();
  const upload = useRef<HTMLInputElement>(null);
  const {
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
  } = usePluginMarket({ runtimeBusy, onBusyChange, onDirtyChange });
  const {
    tab,
    domain,
    installed,
    catalog,
    profiles,
    loading,
    catalogLoading,
    catalogLoaded,
    inventoryError,
    repositoryError,
    repositoryDisabled,
    pending,
    error,
    notice,
    draft,
    dialog,
  } = state;

  const kindLabel = (kind: string) => (
    Object.prototype.hasOwnProperty.call(KIND_KEYS, kind) ? t(KIND_KEYS[kind]) : kind.replace(/_/g, " ")
  );
  const referenceScope = (scope: string) => {
    const labels: Record<string, string> = {
      profile: t("market.scope.profile"),
      accepted: t("market.scope.accepted"),
      running: t("market.scope.running"),
    };
    return Object.prototype.hasOwnProperty.call(labels, scope) ? labels[scope] : scope.replace(/_/g, " ");
  };
  const matches = (text: string) => text.toLowerCase().includes(query.trim().toLowerCase());
  const capabilities = (item: InstalledPackage | MarketPackage) => item.contributions
    .map((part) => `${part.kind} ${kindLabel(part.kind)} ${part.selection.contribution_id}`).join(" ");
  const matchesDomain = (item: InstalledPackage | MarketPackage) =>
    domain === "all" || item.contributions.some((part) => MODULE_FOR_KIND[part.kind] === domain);
  const displayedInstalled = installed.filter((item) =>
    matchesDomain(item) && matches(`${item.package_id} ${item.label} ${item.version} ${item.description ?? ""} ${capabilities(item)}`));
  const displayedCatalog = catalog.filter((item) =>
    matchesDomain(item) && matches(`${item.package_id} ${item.display_name} ${item.version} ${item.description ?? ""} ${capabilities(item)}`));

  return <div className="settings-workspace plugin-market">
    <aside className="explorer">
      <div className="explorer-heading">{t("market.plugins")}</div>
      <nav className="workspace-navigation" aria-label={t("market.library")}>
        <button className={`explorer-item ${tab === "installed" ? "selected" : ""}`} aria-current={tab === "installed" ? "page" : undefined}
          onClick={() => setTab("installed")}><Icon name="plug" /><span>{t("market.installed")}</span><span className="count">{installed.length}</span></button>
        <button className={`explorer-item ${tab === "repository" ? "selected" : ""}`} aria-current={tab === "repository" ? "page" : undefined}
          onClick={() => setTab("repository")}><Icon name="folder" /><span>{t("market.repository")}</span></button>
        <button className={`explorer-item ${tab === "guide" ? "selected" : ""}`} aria-current={tab === "guide" ? "page" : undefined}
          onClick={() => setTab("guide")}><Icon name="profile" /><span>{t("market.guide")}</span></button>
      </nav>
      <div className="explorer-footer"><strong>{t("market.versionHeading")}</strong>
        <p>{t("market.installHint")}</p>
        <p>{t("market.versionHint")}</p>
        {onOpenSetup && <button className="text-button" disabled={locked || draft !== null} onClick={onOpenSetup}>{t("market.openSetup")}<Icon name="chevron" /></button>}
      </div>
    </aside>
    <section className="settings-editor">
      <div className="breadcrumbs">{t("market.plugins")}<Icon name="chevron" />{tab === "guide" ? t("market.guide") : tab === "installed" ? t("market.installedHeading") : t("market.signedRepository")}</div>
      <header className="editor-heading"><div><p className="eyebrow">{t("market.library")}</p><h1>{tab === "guide" ? t("market.guide") : tab === "installed" ? t("market.installedHeading") : t("market.repositoryHeading")}</h1>
        <p>{tab === "guide" ? t("market.guideIntro") : t("market.intro")}</p></div>
        <button disabled={locked} onClick={() => { if (tab === "guide") setTab("installed"); upload.current?.click(); }}><Icon name="plus" />{t("market.installZip")}</button>
        <input ref={upload} type="file" accept=".zip,application/zip" hidden aria-label={t("market.zipLabel")} onChange={(event) => {
          const file = event.target.files?.[0]; event.target.value = "";
          if (file) void run("market.installing", () => api.upload(file), "market.installedNotice", { name: file.name });
        }} />
      </header>
      <div className="market-body">
        {tab === "guide" ? <DecoderDeveloperGuide /> : <>
        <nav className="actions" aria-label={t("profiles.packageDomain")}>
          <button aria-pressed={domain === "all"} onClick={() => setDomain("all")}>{t("profiles.allDomains")}</button>
          {configurationModules.map((module) => <button key={module} aria-pressed={domain === module} onClick={() => setDomain(module)}>{t(`profiles.module.${module}`)}</button>)}
        </nav>
        <div className="market-toolbar"><label className="market-search"><Icon name="search" /><input type="search" aria-label={t("market.searchLabel")}
          placeholder={t("market.searchPlaceholder")} value={query} onChange={(event) => setQuery(event.target.value)} /></label>
          {query && <button onClick={() => setQuery("")}>{t("market.clearSearch")}</button>}
          <button disabled={pending !== null || loading || catalogLoading} onClick={() => { void reload(); if (tab === "repository") void loadCatalog(); }}><Icon name="refresh" />{t("market.refresh")}</button></div>
        {(tab === "installed" ? !loading && !inventoryError : catalogLoaded && !catalogLoading && !repositoryError) && <p className="meta" role="status">{t(tab === "installed" ? "market.installedCount" : "market.repositoryCount", {
          shown: tab === "installed" ? displayedInstalled.length : displayedCatalog.length,
          total: tab === "installed" ? installed.length : catalog.length,
        })}</p>}
        <p className="meta">{t("market.trustHint")}</p>
        {runtimeBusy && <p className="market-banner" role="status">{t("market.runtimeBusy")}</p>}
        {pending && <p className="market-banner" role="status">{t(pending.key, pending.params)}</p>}
        {error && <p className="error" role="alert">{error.kind === "key" ? t(error.key) : error.message}</p>}
        {inventoryError && <p className="error" role="alert">{t("market.inventoryError", { error: inventoryError })}</p>}
        {notice && <p className="success" role="status">{t(notice)}</p>}
        {draft && <section className="market-version-editor" aria-labelledby="version-profile-title">
          <div className="market-section-heading"><div><h2 id="version-profile-title">{t("market.createFor", { version: draft.target.version })}</h2><span className="meta">{draft.target.package_id} · {t("market.separateProfile")}</span></div>
            <button className="icon-button" aria-label={t("market.closeEditor")} disabled={locked} onClick={closeDraft}><Icon name="close" /></button></div>
          <label>{t("market.sourceProfile")}<select value={draft.sourceId} disabled={locked} onChange={(event) => openVersion(draft.target, profiles.find((item) => item.profile_id === event.target.value))}>
            {sourcesFor(draft.target).map((item) => <option key={item.profile_id} value={item.profile_id}>{item.name} · {item.selection.version}</option>)}</select></label>
          <label>{t("market.newProfileName")}<input value={draft.name} maxLength={64} disabled={locked} onChange={(event) => updateDraft({ name: event.target.value })} /></label>
          <label className="market-checkbox"><input type="checkbox" checked={draft.custom} disabled={locked} onChange={(event) => updateDraft({ custom: event.target.checked })} />{t("market.editParameters")}</label>
          {draft.custom && <label>{t("market.parameters")}<textarea rows={7} value={draft.parameters} spellCheck={false} disabled={locked}
            onChange={(event) => updateDraft({ parameters: event.target.value })} /></label>}
          <p className="meta">{t("market.previewHint")}</p>
          <button disabled={unavailable || !draft.name.trim()} onClick={() => void preview()}>{t("market.preview")}</button>
          {draft.proposal && <div className="market-version-preview"><h3>{t("market.reviewed")}</h3>
            <p>{draft.proposal.name} · {draft.proposal.selection.version} · {t("market.schemaVersion", { version: draft.proposal.configuration_version })}</p>
            <pre>{JSON.stringify(draft.proposal.parameters, null, 2)}</pre>
            {!draft.proposal.target_enabled && <p className="meta">{t("market.enablePreview")}</p>}
            <button className="primary" disabled={unavailable || !draft.proposal.target_enabled} onClick={() => void saveVersion()}>{t("market.create")}</button>
            <p className="meta">{t("market.unchanged")}</p></div>}
        </section>}
        {tab === "installed" ? <div className="market-list" aria-busy={loading}>
          {loading && installed.length === 0 ? <p className="market-empty">{t("market.loading")}</p>
            : !inventoryError && displayedInstalled.length === 0 && <p className="market-empty">{installed.length ? t("market.noInstalledMatch") : t("market.noInstalled")}</p>}
          {displayedInstalled.map((item) => {
            const references = item.references ?? [];
            const blocked = references.length > 0;
            const broken = Boolean(item.error);
            return <article className="market-package" key={packageIdentity(item)}><div className="market-package-icon"><Icon name="plug" /></div><div className="market-package-detail">
              <div className="market-package-heading"><h2>{item.label}</h2><span className="market-version">{item.version}</span><span className={`market-state ${item.enabled ? "enabled" : ""}`}>{item.enabled ? t("market.enabled") : t("market.disabled")}</span></div>
              <p className="market-identity">{item.package_id}</p><p>{item.description || t("market.defaultDescription")}</p>
              <div className="market-capabilities">{item.contributions.map((part) => <span key={part.selection.contribution_id}>{kindLabel(part.kind)} · {part.selection.contribution_id}</span>)}</div>
              {item.error && <p className="error" role="alert">{item.error}</p>}
              {!broken && !item.available && <p className="meta">{t("market.localIncompatibleHint")}</p>}
              {blocked && <details className="market-references"><summary>{t(references.length === 1 ? "market.oneReference" : "market.references", { count: references.length })}</summary><ul>
                {references.map((reference, index) => <li key={`${reference.scope}-${reference.identifier}-${index}`}><strong>{referenceScope(reference.scope)}</strong> · {profiles.find((profile) => profile.profile_id === reference.identifier)?.name ?? reference.identifier}</li>)}</ul>
                <p className="meta">{t("market.referencesHint")}</p></details>}
              <div className="actions"><button disabled={unavailable || (item.enabled ? blocked : broken)} title={item.enabled && blocked ? t("market.referencedTitle") : undefined}
                onClick={() => void run(item.enabled ? "market.disabling" : "market.enabling", () => api.setEnabled(item, !item.enabled), item.enabled ? "market.disabledNotice" : "market.enabledNotice")}>{item.enabled ? t("market.disable") : t("market.enable")}</button>
                <button disabled={unavailable || sourcesFor(item).length === 0 || broken} onClick={() => openVersion(item)}><Icon name="copy" />{t("market.createVersionProfile")}</button>
                <button className="text-button danger" disabled={unavailable || item.enabled || blocked} title={item.enabled ? t("market.disableFirst") : undefined}
                  onClick={() => setDialog(item)}>{t("market.remove")}</button></div>
            </div></article>;
          })}
        </div> : <div className="market-list" aria-busy={catalogLoading}>
          {catalogLoading && <p className="market-empty">{t("market.verifying")}</p>}
          {!catalogLoading && repositoryDisabled ? <div className="market-empty"><h2>{t("market.repositoryUnavailable")}</h2><p>{t("market.configureRepository")}</p><p>{t("market.localZip")}</p><p className="meta">{repositoryError}</p></div>
            : repositoryError ? <p className="error" role="alert">{t("market.repositoryError", { error: repositoryError })}</p>
            : !catalogLoading && displayedCatalog.length === 0 && <p className="market-empty">{catalog.length ? t("market.noRepositoryMatch") : t("market.noRepositoryPackages")}</p>}
          {!repositoryError && displayedCatalog.map((item) => {
            const present = installed.some((local) => packageIdentity(local) === packageIdentity(item));
            return <article className="market-package" key={packageIdentity(item)}><div className="market-package-icon"><Icon name="folder" /></div><div className="market-package-detail">
              <div className="market-package-heading"><h2>{item.display_name}</h2><span className="market-version">{item.version}</span></div>
              <p className="market-identity">{item.package_id} · {item.repository_id}</p><p>{item.description}</p>
              <div className="market-capabilities">{item.contributions.map((part) => <span key={part.selection.contribution_id}>{kindLabel(part.kind)}</span>)}</div>
              <p className="meta">{(item.size / 1024 / 1024).toFixed(1)} MB{item.platforms.length ? ` · ${item.platforms.join(", ")}` : ""}{item.api_version ? t("market.pluginApi", { version: item.api_version }) : ""}</p>
              <button disabled={unavailable || present || catalogLoading} onClick={() => void run("market.installing", () => api.install(item), "market.verifiedInstalled", { name: packageIdentity(item) })}>{present ? t("market.installed") : t("market.installVersion", { version: item.version })}</button>
            </div></article>;
          })}
        </div>}
        </>}
      </div>
    </section>
    {dialog && <ConfigDialog title={t("market.removeTitle")} message={t("market.removeMessage", { identity: packageIdentity(dialog) })}
      confirmLabel={t("market.removeConfirm")} onConfirm={() => {
        const item = dialog; setDialog(null); void run("market.removing", () => api.remove(item), "market.removedNotice");
      }} onCancel={() => setDialog(null)} />}
  </div>;
}
