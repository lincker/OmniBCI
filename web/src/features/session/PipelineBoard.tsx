/** Session pipeline board: Engine group (Acquisition -> Processing) + independent outputs. */
import { useConsole } from "../../app/ConsoleProvider";
import type { ConfigurationModule } from "../../api/plugin-config";
import { isIndependentModule } from "../../domain/module-state";
import { PIPELINE_STEPS, derivePipelineOverview } from "../../domain/pipeline";
import { currentBindings } from "../../hooks/useCurrentConfiguration";
import { useI18n } from "../../i18n";
import { StatusRing } from "../../shared/ui";
import { WorkbenchIcon as Icon } from "../../shared/ui/WorkbenchIcon";
import { PipelineNodeCard } from "./PipelineNodeCard";

export function PipelineBoard({
  activeDrawer,
  onOpenModule,
}: {
  activeDrawer: ConfigurationModule | null;
  onOpenModule: (module: ConfigurationModule) => void;
}) {
  const { t } = useI18n();
  const { engine, acquisition, runtime, current, runtimeControls } = useConsole();
  const { stimulation, actuation, start, stop, operationReason, readyFor } = runtimeControls;

  const engineAvailable = engine.data !== null && !engine.error;
  const engineRunning = !!engine.data?.running;
  const recovery = runtime.status?.recovery ?? {};
  const engineStartReason =
    operationReason("engine", true) ??
    (!engineAvailable ? t("run.reason.engineUnavailable") : engineRunning ? t("run.reason.alreadyRunning") : null);
  const engineStopReason = stop.pending
    ? t("feedback.busy")
    : !engineAvailable
      ? t("run.reason.engineUnavailable")
      : !engineRunning && !runtimeControls.busy && !runtime.inProgress && !Object.keys(recovery).some((m) => !isIndependentModule(m))
        ? t("run.reason.notRunning")
        : null;

  const bindingsFor = (module: ConfigurationModule) =>
    currentBindings(module, current.entries, current.filterOrder, current.modules[module].activation);

  const moduleViews = Object.fromEntries(
    PIPELINE_STEPS.map((step) => [step.id, runtimeControls.module(step.id)]),
  ) as Record<ConfigurationModule, ReturnType<typeof runtimeControls.module>>;

  const moduleSnapshots = Object.fromEntries(
    PIPELINE_STEPS.map((step) => {
      const state = moduleViews[step.id];
      const acqActions = step.id === "acquisition" ? [state.read, state.stopRead] : [];
      return [step.id, {
        active: state.active,
        connected: state.connected,
        reading: state.reading,
        readingLabel: state.readingLabel,
        status: state.status,
        progress: state.progress,
        waitingForEngine: state.waitingForEngine,
        restartNeeded: state.restartNeeded,
        recoveryReason: state.recoveryReason,
        faultNotice: state.faultNotice,
        startPending: state.start.pending,
        stopPending: state.stop.pending,
        readPending: step.id === "acquisition" ? state.read.pending : false,
        stopReadPending: step.id === "acquisition" ? state.stopRead.pending : false,
        hasError: [state.start, state.stop, ...acqActions].some((action) => !!action.error),
      }];
    }),
  ) as Record<ConfigurationModule, import("../../domain/pipeline").ModuleSnapshotForPipeline>;

  const configuredByModule = Object.fromEntries(
    PIPELINE_STEPS.map((step) => [
      step.id,
      !readyFor(step.id) || bindingsFor(step.id).some((item) => item.slot === step.slot),
    ]),
  ) as Record<ConfigurationModule, boolean>;

  const { steps } = derivePipelineOverview({
    configuredByModule,
    modules: moduleSnapshots,
    t,
  });

  const renderNode = (id: ConfigurationModule, eyebrow: string) => {
    const step = steps.find((item) => item.id === id)!;
    return (
      <PipelineNodeCard
        step={step}
        eyebrow={eyebrow}
        selected={activeDrawer === id}
        state={moduleViews[id]}
        bindings={readyFor(id) ? bindingsFor(id) : []}
        acquisitionData={acquisition.data}
        signalData={id === "processing" ? runtimeControls.signal.data : null}
        engineRunning={engineRunning}
        engineStartReason={engineStartReason}
        onStartEngine={() => { if (!engineStartReason) void start.run(); }}
        onOpenModule={onOpenModule}
      />
    );
  };

  const engineBoxState = start.error || stop.error || engine.error ? "error" : engineRunning ? "ok" : "idle";

  return (
    <section className="pipeline-board" aria-label={t("pipeline.label")}>
      <div className="engine-box" data-state={engineBoxState} role="region" aria-label={t("run.engineControls")}>
        <header className="engine-box-head">
          <div>
            <div className="engine-box-title">
              <Icon name="settings" />
              <span>{t("run.engine")}</span>
              <span className="node-status" data-tone={engineAvailable && engineRunning ? "ok" : engine.error ? "err" : undefined}>
                <StatusRing tone={!engineAvailable ? "err" : start.pending || stop.pending ? "busy" : engineRunning ? "ok" : "idle"} />
                <span>{!engineAvailable ? t("run.engineUnavailable") : engineRunning ? t("run.engineRunning") : t("run.engineStopped")}</span>
              </span>
            </div>
            <p className="meta">{start.error ?? stop.error ?? engine.error?.message ?? t("session.engineSubtitle")}</p>
          </div>
          <div className="node-actions">
            {!engineRunning ? (
              <button
                type="button"
                className="primary"
                disabled={!!engineStartReason}
                title={engineStartReason ?? undefined}
                onClick={() => { if (!engineStartReason) void start.run(); }}
              >
                <Icon name="play" />
                {start.pending ? t("run.starting") : t("run.startEngine")}
              </button>
            ) : (
              <button
                type="button"
                className="danger"
                disabled={!!engineStopReason}
                title={engineStopReason ?? undefined}
                onClick={() => { if (!engineStopReason) void stop.run(); }}
              >
                {t("run.stopEngine")}
              </button>
            )}
          </div>
        </header>
        <div className="engine-box-cards">
          {renderNode("acquisition", t("profiles.slotSource"))}
          <div className={`pipeline-arrow${moduleViews.acquisition.reading ? " flowing" : ""}`} aria-hidden="true" />
          {renderNode("processing", t("profiles.slotDecoder"))}
        </div>
      </div>

      <div className="pipeline-bridges" aria-hidden="true">
        <div className="pipeline-bridge">
          <span>{t("session.bridgeTrialSync")}</span>
          <div className={`pipeline-bridge-line bidirectional${stimulation.data?.engine_linked ? " flowing" : ""}`} />
        </div>
        <div className="pipeline-bridge">
          <span>{t("session.bridgeCommands")}</span>
          <div className={`pipeline-bridge-line${actuation.data?.engine_linked ? " flowing" : ""}`} />
        </div>
      </div>

      <div className="independent-stack">
        {renderNode("stimulation", t("session.independentProcess"))}
        {renderNode("actuation", t("session.optionalIndependent"))}
      </div>
    </section>
  );
}
