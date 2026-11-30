/** Single pipeline node card inside the Session pipeline board. */
import type { AcquisitionStatus } from "../../api/client";
import { selectionId, type ConfigurationModule } from "../../api/plugin-config";
import type { ModuleConfigurationRequest } from "../../api/runtime-config";
import type { SignalConfiguration } from "../../api/signal-config";
import type { PipelineStepView } from "../../domain/pipeline";
import type { RuntimeControls } from "../../hooks/useRuntimeControls";
import { translatePluginName, useI18n } from "../../i18n";
import { StatusRing } from "../../shared/ui";

export function PipelineNodeCard({
  step,
  eyebrow,
  selected,
  state,
  bindings,
  acquisitionData,
  signalData,
  engineRunning,
  engineStartReason,
  onStartEngine,
  onOpenModule,
}: {
  step: PipelineStepView;
  eyebrow: string;
  selected: boolean;
  state: ReturnType<RuntimeControls["module"]>;
  bindings: ModuleConfigurationRequest["bindings"];
  acquisitionData: AcquisitionStatus | null;
  signalData?: SignalConfiguration | null;
  engineRunning: boolean;
  engineStartReason: string | null;
  onStartEngine: () => void;
  onOpenModule: (module: ConfigurationModule) => void;
}) {
  const { t } = useI18n();
  const mainBinding = bindings.find((item) => item.slot === step.slot);
  const pluginId = mainBinding ? selectionId(mainBinding.selection) : "";
  const pluginLabel = mainBinding
    ? translatePluginName(pluginId, `${mainBinding.selection.package_id}/${mainBinding.selection.contribution_id}`, t)
    : null;

  const filterCount =
    step.id === "processing" ? bindings.filter((item) => item.slot.startsWith("processing.filter.")).length : 0;
  const channelSummary =
    step.id === "processing" && signalData
      ? signalData.active_input
        ? signalData.active_input.outputs.length
          ? signalData.active_input.outputs.map((item) => item.name ?? item.source_channel_id).join(", ")
          : t("run.allSourceChannels")
        : t("run.noActiveMapping")
      : null;
  const metaText =
    step.id === "acquisition" && acquisitionData?.sample_rate != null && acquisitionData?.channel_count != null
      ? t("run.acquisitionDetails", { sampleRate: acquisitionData.sample_rate, channelCount: acquisitionData.channel_count })
      : step.id === "processing" && mainBinding
        ? `${t("profiles.slotFilters")}: ${filterCount}`
        : mainBinding
          ? `v${mainBinding.selection.version}`
          : step.optional
            ? t("pipeline.optional")
            : "";

  const statusText = step.waitingForEngine
    ? t("session.waitingForEngine")
    : (step.id === "stimulation" || step.id === "actuation") && state.active && state.engineLinked
      ? t("session.linkedToEngine")
      : step.status;

  const ringTone =
    step.phase === "failed" ? "err"
      : step.phase === "working" ? "busy"
        : step.phase === "unconfigured" ? "empty"
          : step.phase === "done" && !step.waitingForEngine ? "ok"
            : step.phase === "partial" || step.waitingForEngine ? "partial" : "idle";

  const needsEngineShortcut = step.inEngine && !engineRunning;
  const recovering = Boolean(step.recoveryReason);
  const primaryAction =
    step.id === "acquisition" && state.connected && !state.reading ? state.read
      : step.id === "acquisition" && state.reading ? state.stopRead
        : recovering && (state.connected || !!state.start.reason) ? state.stop
          : state.active ? state.stop : state.start;

  const restartBusy =
    Boolean(state.restart?.pending) ||
    state.stop.pending ||
    state.start.pending ||
    state.read.pending ||
    state.stopRead.pending;

  const restartModule = () => {
    if (restartBusy) return;
    void state.restart?.run();
  };

  const firstError = [
    state.start.error,
    state.stop.error,
    step.id === "acquisition" ? state.read.error : null,
    step.id === "acquisition" ? state.stopRead.error : null,
  ].find(Boolean);

  return (
    <article
      id={`pipeline-node-${step.id}`}
      className={`pipeline-node${selected ? " selected" : ""}`}
      data-phase={step.phase}
    >
      <button
        type="button"
        className="node-card-trigger"
        aria-label={`${t(step.label)} · ${t("session.configureModule")}`}
        onClick={() => onOpenModule(step.id)}
      >
        <span className="node-eyebrow">{eyebrow}</span>
        <span className="node-heading-row">
          <span className="node-title">{t(step.label)}</span>
          <span className="meta">{t("session.configureModule")}</span>
        </span>
        {pluginLabel ? (
          <span className="node-plugin-name">{pluginLabel}</span>
        ) : (
          <span className="node-plugin-empty">
            {step.id === "actuation" ? t("session.addEffector") : t("session.selectPlugin")}
          </span>
        )}
        {(metaText || channelSummary) && (
          <span className="node-meta">
            {metaText}
            {metaText && channelSummary ? " · " : ""}
            {channelSummary ? <strong>{channelSummary}</strong> : null}
          </span>
        )}
      </button>

      {step.recoveryReason && (
        <div className="node-recovery-banner" role="alert">
          <strong>{t("session.recoveryBannerTitle")}</strong>
          <span>{step.recoveryReason}</span>
        </div>
      )}

      {!step.recoveryReason && step.faultNotice && (
        <p className="node-fault-notice meta" role="status">
          {t("session.actuationFaultNotice", { detail: step.faultNotice })}
        </p>
      )}

      {step.restartNeeded && (
        <div className="node-restart-banner" role="status">
          <span>{t("session.restartNeeded")}</span>
          <button type="button" disabled={restartBusy} onClick={restartModule}>
            {t(step.id === "acquisition" ? "session.reconnectAction" : "session.restartAction")}
          </button>
        </div>
      )}

      {firstError && <p className="error meta" role="alert">{firstError}</p>}

      <div className="node-footer">
        <span
          className="node-status"
          data-tone={ringTone === "ok" ? "ok" : ringTone === "err" ? "err" : ringTone === "busy" ? "busy" : undefined}
        >
          <StatusRing tone={ringTone} />
          <span>{statusText}</span>
        </span>
        <div className="node-actions">
          {needsEngineShortcut && step.configured ? (
            <button type="button" disabled={!!engineStartReason} title={engineStartReason ?? undefined} onClick={onStartEngine}>
              {t("run.startEngine")}
            </button>
          ) : step.configured ? (
            <button
              type="button"
              className={primaryAction === state.stop || primaryAction === state.stopRead ? undefined : "primary"}
              disabled={!!primaryAction.reason}
              title={primaryAction.reason ?? undefined}
              onClick={() => { if (!primaryAction.reason) void primaryAction.run(); }}
            >
              {primaryAction.label}
            </button>
          ) : null}
        </div>
      </div>
    </article>
  );
}
