/** React hook binding pure session orchestration to shared runtimeControls and live refresh values. */
import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError } from "../../api/client";
import type { ConfigurationModule } from "../../api/plugin-config";
import type { ConsoleContextValue } from "../../app/ConsoleProvider";
import { moduleActivity } from "../../domain/module-state";
import {
  executeSessionStart,
  executeSessionStop,
  type SessionRunnerSnapshot,
  type SessionSkippedStep,
  type SessionStepFailure,
} from "../../domain/session-runner";
import { currentBindings } from "../../hooks/useCurrentConfiguration";
import type { RuntimeActionResult } from "../../hooks/useRuntimeControls";
import { useI18n } from "../../i18n";

export interface SessionRunnerController {
  phase: "idle" | "starting" | "stopping";
  progress: { done: number; total: number; current: string } | null;
  failures: SessionStepFailure[];
  skipped: SessionSkippedStep[];
  notice: string | null;
  anyRunning: boolean;
  startSession: () => Promise<{ planned: number; ok: boolean }>;
  stopSession: () => Promise<void>;
  dismissFailures: () => void;
}

const formatErr = (cause: unknown): string =>
  cause instanceof ApiError ? `[${cause.code}] ${cause.message}` : cause instanceof Error ? cause.message : String(cause);

const assertActionOk = <T,>(result: RuntimeActionResult<T>, fallback: string): RuntimeActionResult<T> => {
  if (!result.ok) throw new Error(result.error ?? fallback);
  return result;
};

export function useSessionRunner(consoleCtx: ConsoleContextValue): SessionRunnerController {
  const { t } = useI18n();
  const { engine, runtimeControls } = consoleCtx;
  const [phase, setPhase] = useState<"idle" | "starting" | "stopping">("idle");
  const [progress, setProgress] = useState<{ done: number; total: number; current: string } | null>(null);
  const [failures, setFailures] = useState<SessionStepFailure[]>([]);
  const [skipped, setSkipped] = useState<SessionSkippedStep[]>([]);
  const [notice, setNotice] = useState<string | null>(null);
  const noticeTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const cancelRef = useRef(false);
  const stoppingRef = useRef(false);
  const inFlightStartRef = useRef<Promise<unknown> | null>(null);
  const startedTargetsRef = useRef(new Set<"engine" | "stimulation" | "actuation">());
  const latestRef = useRef(consoleCtx);
  latestRef.current = consoleCtx;

  const clearNotice = useCallback(() => {
    if (noticeTimerRef.current) { clearTimeout(noticeTimerRef.current); noticeTimerRef.current = null; }
    setNotice(null);
  }, []);

  const flashNotice = useCallback((message: string) => {
    if (noticeTimerRef.current) clearTimeout(noticeTimerRef.current);
    setNotice(message);
    noticeTimerRef.current = setTimeout(() => { noticeTimerRef.current = null; setNotice(null); }, 4000);
  }, []);

  useEffect(() => () => { if (noticeTimerRef.current) clearTimeout(noticeTimerRef.current); }, []);

  const refreshAll = async () => {
    const ctx = latestRef.current;
    const [engRes, rtRes, acqRes, stimRes, actRes] = await Promise.allSettled([
      ctx.engine.refresh(),
      ctx.runtime.refresh(),
      ctx.acquisition.refresh(),
      ctx.runtimeControls.stimulation.refresh(),
      ctx.runtimeControls.actuation.refresh(),
      ctx.runtimeControls.signal.refresh(),
    ]);
    return {
      engine: engRes.status === "fulfilled" ? engRes.value ?? ctx.engine.data : ctx.engine.data,
      runtime: rtRes.status === "fulfilled" ? rtRes.value ?? ctx.runtime.status : ctx.runtime.status,
      acquisition: acqRes.status === "fulfilled" ? acqRes.value ?? ctx.acquisition.data : ctx.acquisition.data,
      stimulation: stimRes.status === "fulfilled" ? stimRes.value ?? ctx.runtimeControls.stimulation.data : ctx.runtimeControls.stimulation.data,
      actuation: actRes.status === "fulfilled" ? actRes.value ?? ctx.runtimeControls.actuation.data : ctx.runtimeControls.actuation.data,
    };
  };

  const blockedReason = (ctx: ConsoleContextValue, mod: ConfigurationModule): string | null =>
    ctx.current.modules[mod].error ?? (ctx.current.modules[mod].conflicted ? t("profiles.acceptedChanged") : null);

  const buildSnapshot = (
    override?: Partial<{
      engine: ConsoleContextValue["engine"]["data"];
      runtime: ConsoleContextValue["runtime"]["status"];
      acquisition: ConsoleContextValue["acquisition"]["data"];
      stimulation: ConsoleContextValue["runtimeControls"]["stimulation"]["data"];
      actuation: ConsoleContextValue["runtimeControls"]["actuation"]["data"];
    }>,
  ): SessionRunnerSnapshot => {
    const ctx = latestRef.current;
    const hasSlot = (mod: ConfigurationModule, slot: string) =>
      currentBindings(mod, ctx.current.entries, ctx.current.filterOrder, ctx.current.modules[mod].activation).some((b) => b.slot === slot);
    const engineData = override && "engine" in override ? override.engine ?? null : ctx.engine.data;
    const acqData = override && "acquisition" in override ? override.acquisition ?? null : ctx.acquisition.data;
    const stimData = override && "stimulation" in override ? override.stimulation ?? null : ctx.runtimeControls.stimulation.data;
    const actData = override && "actuation" in override ? override.actuation ?? null : ctx.runtimeControls.actuation.data;
    const rtData = override && "runtime" in override ? override.runtime ?? null : ctx.runtime.status;
    const statusInput = { engine: engineData, acquisition: acqData, stimulation: stimData, actuation: actData, runtimeStatus: rtData };
    const acq = moduleActivity("acquisition", statusInput);
    const proc = moduleActivity("processing", statusInput);
    const stim = moduleActivity("stimulation", statusInput);
    const act = moduleActivity("actuation", statusInput);
    return {
      engineRunning: !!engineData?.running,
      acquisitionConfigured: hasSlot("acquisition", "acquisition.source"),
      sourceConnected: acq.connected,
      sourceReading: !!acqData?.streaming,
      processingConfigured: hasSlot("processing", "processing.decoder") && hasSlot("processing", "processing.epoch_detector"),
      processingActive: proc.active,
      stimulationConfigured: hasSlot("stimulation", "stimulation.paradigm"),
      stimulationActive: stim.started,
      stimulationStoppable: stim.stoppable,
      actuationConfigured: hasSlot("actuation", "actuation.effector"),
      actuationActive: act.started,
      actuationStoppable: act.stoppable,
      blocked: {
        acquisition: blockedReason(ctx, "acquisition"),
        processing: blockedReason(ctx, "processing"),
        stimulation: blockedReason(ctx, "stimulation"),
        actuation: blockedReason(ctx, "actuation"),
      },
    };
  };

  const moduleLabel = (mod: "processing" | "stimulation" | "actuation") =>
    t(mod === "processing" ? "run.signalProcessing" : mod === "stimulation" ? "run.stimulation" : "run.actuation");

  const runWrapped = async (fn: () => Promise<void>) => {
    try { await fn(); } catch (cause) { throw new Error(formatErr(cause)); }
  };

  const startSession = useCallback(async (): Promise<{ planned: number; ok: boolean }> => {
    if (phase !== "idle" || inFlightStartRef.current || stoppingRef.current) return { planned: 0, ok: false };
    cancelRef.current = false;
    startedTargetsRef.current.clear();
    clearNotice();
    setFailures([]);
    setSkipped([]);
    setPhase("starting");

    let liveEngine = latestRef.current.engine.data;
    let liveRuntime = latestRef.current.runtime.status;
    let liveAcq = latestRef.current.acquisition.data;
    let liveStim = latestRef.current.runtimeControls.stimulation.data;
    let liveAct = latestRef.current.runtimeControls.actuation.data;
    let acqRevision = latestRef.current.current.modules.acquisition.activation?.revision ?? null;
    let processingRevision = liveRuntime?.applied?.processing ?? null;

    const readLiveSnapshot = () =>
      buildSnapshot({ engine: liveEngine, runtime: liveRuntime, acquisition: liveAcq, stimulation: liveStim, actuation: liveAct });

    const run = executeSessionStart({
      readSnapshot: readLiveSnapshot,
      labels: {
        engine: t("run.startEngine"), connect: t("run.connect"), read: t("run.startReading"),
        processing: t("run.startProcessing"), stimulation: t("run.launchStimulation"), actuation: t("run.startActuation"),
      },
      isCancelled: () => cancelRef.current,
      onProgress: (next) => { if (!stoppingRef.current) setProgress(next); },
      startEngine: () => runWrapped(async () => {
        const res = assertActionOk(await latestRef.current.runtimeControls.start.run(), t("session.error.engineNotRunning"));
        startedTargetsRef.current.add("engine");
        liveEngine = res.refreshed?.engine ?? liveEngine;
        liveRuntime = res.refreshed?.runtime ?? liveRuntime;
        liveAcq = res.refreshed?.acquisition ?? liveAcq;
        liveStim = res.refreshed?.stimulation ?? liveStim;
        liveAct = res.refreshed?.actuation ?? liveAct;
        if (!liveEngine?.running) throw new Error(t("session.error.engineNotRunning"));
      }),
      connectAcquisition: () => runWrapped(async () => {
        const ctx = latestRef.current;
        const blocked = blockedReason(ctx, "acquisition");
        if (blocked) throw new Error(blocked);
        const res = assertActionOk(await ctx.runtimeControls.connectCurrent.run(), t("session.error.connectFailed"));
        startedTargetsRef.current.add("engine");
        if (res.value?.revision) acqRevision = res.value.revision;
        liveAcq = res.value?.status ?? res.refreshed?.acquisition ?? liveAcq;
      }),
      startReading: (requireProcessing) => runWrapped(async () => {
        const ctx = latestRef.current;
        const generation = liveRuntime?.generation ?? (await ctx.runtime.refresh())?.generation ?? null;
        if (generation && !liveRuntime?.generation) liveRuntime = { ...(liveRuntime ?? {} as NonNullable<typeof liveRuntime>), generation };
        const connectionId = liveAcq?.connection_id ?? (await ctx.acquisition.refresh())?.connection_id ?? null;
        const revision = acqRevision ?? ctx.current.modules.acquisition.activation?.revision ?? null;
        if (!generation || !connectionId || !revision) throw new Error(t("run.reason.notConnected"));
        if (requireProcessing) {
          const signal = await ctx.runtimeControls.signal.refresh();
          const receipt = signal?.readiness.receipt;
          if (!signal?.readiness.ready || signal.source_error || !processingRevision ||
              receipt?.generation !== generation || receipt.connection_id !== connectionId ||
              receipt.acquisition_revision !== revision || receipt.processing_revision !== processingRevision) {
            throw new Error(signal?.source_error || t("session.error.inputNotReady"));
          }
        }
        if (cancelRef.current) return;
        const res = assertActionOk(
          await ctx.runtimeControls.readCurrent.run({ expected_revision: revision, generation, connection_id: connectionId }),
          t("session.error.moduleFailed"),
        );
        liveAcq = res.value ?? res.refreshed?.acquisition ?? liveAcq;
      }),
      startProcessing: () => runWrapped(async () => {
        const ctx = latestRef.current;
        const blocked = blockedReason(ctx, "processing");
        if (blocked) throw new Error(blocked);
        const res = assertActionOk(
          await ctx.runtimeControls.startProcessing.run(),
          t("session.error.moduleStartFailed", { module: moduleLabel("processing") }),
        );
        startedTargetsRef.current.add("engine");
        liveEngine = res.refreshed?.engine ?? liveEngine;
        liveRuntime = res.refreshed?.runtime ?? liveRuntime;
        processingRevision = res.value?.target_revisions.processing ?? liveRuntime?.applied?.processing ?? null;
      }),
      startStimulation: () => runWrapped(async () => {
        const ctx = latestRef.current;
        const blocked = blockedReason(ctx, "stimulation");
        if (blocked) throw new Error(blocked);
        const res = assertActionOk(
          await ctx.runtimeControls.launch.run(),
          t("session.error.moduleStartFailed", { module: moduleLabel("stimulation") }),
        );
        startedTargetsRef.current.add("stimulation");
        liveStim = res.refreshed?.stimulation ?? liveStim;
        liveRuntime = res.refreshed?.runtime ?? liveRuntime;
      }),
      startActuation: () => runWrapped(async () => {
        const ctx = latestRef.current;
        const blocked = blockedReason(ctx, "actuation");
        if (blocked) throw new Error(blocked);
        const res = assertActionOk(
          await ctx.runtimeControls.startActuation.run(),
          t("session.error.moduleStartFailed", { module: moduleLabel("actuation") }),
        );
        startedTargetsRef.current.add("actuation");
        liveAct = res.refreshed?.actuation ?? liveAct;
        liveRuntime = res.refreshed?.runtime ?? liveRuntime;
      }),
      stopEngine: async () => { assertActionOk(await latestRef.current.runtimeControls.stop.run(), t("session.error.moduleFailed")); },
      stopStimulation: async () => { assertActionOk(await latestRef.current.runtimeControls.stopStim.run(), t("session.error.moduleFailed")); },
      stopActuation: async () => { assertActionOk(await latestRef.current.runtimeControls.stopActuation.run(), t("session.error.moduleFailed")); },
    });

    inFlightStartRef.current = run;
    try {
      const outcome = await run;
      if (!stoppingRef.current && !cancelRef.current) {
        setFailures(outcome.failures);
        setSkipped(outcome.skipped);
        if (outcome.ok && outcome.planned > 0) flashNotice(t("session.startedNotice"));
      }
      return { planned: outcome.planned, ok: outcome.ok };
    } finally {
      if (inFlightStartRef.current === run) inFlightStartRef.current = null;
      if (!stoppingRef.current) {
        await refreshAll();
        setProgress(null);
        setPhase("idle");
      }
    }
  }, [clearNotice, flashNotice, phase, t]);

  const stopSession = useCallback(async () => {
    if (stoppingRef.current) return;
    cancelRef.current = true;
    stoppingRef.current = true;
    clearNotice();
    setSkipped([]);
    setPhase("stopping");
    try {
      const errs = await executeSessionStop({
        readSnapshot: () => buildSnapshot(),
        labels: { engine: t("run.engine"), stimulation: t("run.stimulation"), actuation: t("run.actuation") },
        stopEngine: async () => {
          assertActionOk(await latestRef.current.runtimeControls.stop.run(), t("session.error.moduleFailed"));
          startedTargetsRef.current.delete("engine");
        },
        stopStimulation: async () => {
          assertActionOk(await latestRef.current.runtimeControls.stopStim.run(), t("session.error.moduleFailed"));
          startedTargetsRef.current.delete("stimulation");
        },
        stopActuation: async () => {
          assertActionOk(await latestRef.current.runtimeControls.stopActuation.run(), t("session.error.moduleFailed"));
          startedTargetsRef.current.delete("actuation");
        },
        waitForPendingStarts: async () => {
          const pending = inFlightStartRef.current;
          if (!pending) return false;
          await pending.catch(() => {});
          return true;
        },
        refreshSnapshot: async () => {
          const fresh = await refreshAll();
          const snap = buildSnapshot(fresh);
          const engActive = snap.engineRunning || snap.sourceConnected || snap.sourceReading || snap.processingActive || startedTargetsRef.current.has("engine");
          return {
            ...snap,
            engineRunning: engActive,
            stimulationStoppable: (snap.stimulationStoppable ?? snap.stimulationActive) || startedTargetsRef.current.has("stimulation"),
            actuationStoppable: (snap.actuationStoppable ?? snap.actuationActive) || startedTargetsRef.current.has("actuation"),
          };
        },
      });
      setFailures(errs);
    } finally {
      startedTargetsRef.current.clear();
      await refreshAll();
      stoppingRef.current = false;
      setProgress(null);
      setPhase("idle");
    }
  }, [clearNotice, t]);

  const anyRunning =
    !!engine.data?.running ||
    moduleActivity("stimulation", { stimulation: runtimeControls.stimulation.data, runtimeStatus: consoleCtx.runtime.status }).started ||
    moduleActivity("actuation", { actuation: runtimeControls.actuation.data, runtimeStatus: consoleCtx.runtime.status }).started;

  return {
    phase, progress, failures, skipped, notice, anyRunning, startSession, stopSession,
    dismissFailures: () => { setFailures([]); setSkipped([]); },
  };
}
