/** React hook binding pure session orchestration to live OmniBCI APIs and state. */
import { useCallback, useRef, useState } from "react";
import { api, ApiError } from "../../api/client";
import type { ConfigurationModule } from "../../api/plugin-config";
import { runtimeConfigApi } from "../../api/runtime-config";
import type { ConsoleContextValue } from "../../app/ConsoleProvider";
import {
  executeSessionStart,
  executeSessionStop,
  type SessionRunnerSnapshot,
  type SessionStepFailure,
} from "../../domain/session-runner";
import { currentBindings } from "../../hooks/useCurrentConfiguration";
import { useI18n } from "../../i18n";

export interface SessionRunnerController {
  phase: "idle" | "starting" | "stopping";
  progress: { done: number; total: number; current: string } | null;
  failures: SessionStepFailure[];
  anyRunning: boolean;
  startSession: () => Promise<void>;
  stopSession: () => Promise<void>;
  dismissFailures: () => void;
}

const formatErr = (cause: unknown): string =>
  cause instanceof ApiError ? `[${cause.code}] ${cause.message}` : cause instanceof Error ? cause.message : String(cause);

export function useSessionRunner(consoleCtx: ConsoleContextValue): SessionRunnerController {
  const { t } = useI18n();
  const { engine, runtimeControls } = consoleCtx;
  const [phase, setPhase] = useState<"idle" | "starting" | "stopping">("idle");
  const [progress, setProgress] = useState<{ done: number; total: number; current: string } | null>(null);
  const [failures, setFailures] = useState<SessionStepFailure[]>([]);
  const cancelRef = useRef(false);
  const stoppingRef = useRef(false);
  const inFlightStartRef = useRef<Promise<unknown> | null>(null);
  const startedTargetsRef = useRef(new Set<"engine" | "stimulation" | "actuation">());
  const latestRef = useRef(consoleCtx);
  latestRef.current = consoleCtx;

  const refreshAll = async () => {
    const ctx = latestRef.current;
    await Promise.allSettled([
      ctx.engine.refresh(),
      ctx.runtime.refresh(),
      ctx.acquisition.refresh(),
      ctx.runtimeControls.stimulation.refresh(),
      ctx.runtimeControls.actuation.refresh(),
      ctx.runtimeControls.signal.refresh(),
    ]);
  };

  const blockedReason = (ctx: ConsoleContextValue, mod: ConfigurationModule): string | null =>
    ctx.current.modules[mod].error ?? (ctx.current.modules[mod].conflicted ? t("profiles.acceptedChanged") : null);

  const buildSnapshot = (): SessionRunnerSnapshot => {
    const ctx = latestRef.current;
    const hasSlot = (mod: ConfigurationModule, slot: string) =>
      currentBindings(mod, ctx.current.entries, ctx.current.filterOrder, ctx.current.modules[mod].activation).some((b) => b.slot === slot);
    const stim = ctx.runtimeControls.stimulation.data;
    const act = ctx.runtimeControls.actuation.data;
    return {
      engineRunning: !!ctx.engine.data?.running,
      acquisitionConfigured: hasSlot("acquisition", "acquisition.source"),
      sourceConnected: !!ctx.acquisition.data?.connected,
      sourceReading: !!ctx.acquisition.data?.streaming,
      processingConfigured: hasSlot("processing", "processing.decoder") && hasSlot("processing", "processing.epoch_detector"),
      processingActive: !!ctx.engine.data?.processor_alive,
      stimulationConfigured: hasSlot("stimulation", "stimulation.paradigm"),
      stimulationActive: Boolean(stim?.active || stim?.process_alive || stim?.connected),
      actuationConfigured: hasSlot("actuation", "actuation.effector"),
      actuationActive: Boolean(act?.active || act?.process_alive || act?.connected),
      blocked: {
        acquisition: blockedReason(ctx, "acquisition"),
        processing: blockedReason(ctx, "processing"),
        stimulation: blockedReason(ctx, "stimulation"),
        actuation: blockedReason(ctx, "actuation"),
      },
    };
  };

  const startModule = async (mod: "processing" | "stimulation" | "actuation") => {
    const ctx = latestRef.current;
    const blocked = blockedReason(ctx, mod);
    if (blocked) throw new Error(blocked);
    const config = ctx.current.request(mod);
    const result = await ctx.runtime.execute(
      mod,
      config,
      (body) => api.moduleStart(mod, body),
      (op) => ctx.current.acknowledge(mod, config, op.target_revisions[mod]),
    );
    if (result.status !== "succeeded") throw new Error(result.error ?? `${mod} startup failed.`);
  };

  const runWrapped = async (fn: () => Promise<void>) => {
    try { await fn(); } catch (cause) { throw new Error(formatErr(cause)); }
  };

  const startSession = useCallback(async () => {
    if (phase !== "idle" || inFlightStartRef.current || stoppingRef.current) return;
    cancelRef.current = false;
    startedTargetsRef.current.clear();
    setFailures([]);
    setPhase("starting");
    let connectionId = latestRef.current.acquisition.data?.connection_id ?? null;
    let generation = latestRef.current.runtime.status?.generation ?? null;
    let acqRevision = latestRef.current.current.modules.acquisition.activation?.revision ?? null;

    const run = executeSessionStart({
      readSnapshot: buildSnapshot,
      labels: {
        engine: t("run.startEngine"), connect: t("run.connect"), read: t("run.startReading"),
        processing: t("run.startProcessing"), stimulation: t("run.launchStimulation"), actuation: t("run.startActuation"),
      },
      isCancelled: () => cancelRef.current,
      onProgress: (next) => { if (!stoppingRef.current) setProgress(next); },
      startEngine: () => runWrapped(async () => {
        await api.engineStart();
        startedTargetsRef.current.add("engine");
        const [rt] = await Promise.all([api.engineStatus(), latestRef.current.runtime.refresh(), latestRef.current.engine.refresh()]);
        if (!rt?.running) throw new Error("Engine did not enter running state.");
        generation = latestRef.current.runtime.status?.generation ?? (await runtimeConfigApi.status())?.generation ?? null;
      }),
      connectAcquisition: () => runWrapped(async () => {
        const ctx = latestRef.current;
        const blocked = blockedReason(ctx, "acquisition");
        if (blocked) throw new Error(blocked);
        const config = ctx.current.request("acquisition");
        const op = await ctx.runtime.execute("acquisition", config, api.acqConnect, (res) => {
          acqRevision = res.target_revisions.acquisition;
          ctx.current.acknowledge("acquisition", config, res.target_revisions.acquisition);
        });
        if (op.status !== "succeeded") throw new Error(op.error ?? "Source connection failed.");
        startedTargetsRef.current.add("engine");
        connectionId = (await api.acquisitionStatus())?.connection_id ?? null;
        await ctx.acquisition.refresh();
      }),
      startReading: () => runWrapped(async () => {
        generation ??= (await runtimeConfigApi.status())?.generation ?? null;
        connectionId ??= (await api.acquisitionStatus())?.connection_id ?? null;
        acqRevision ??= latestRef.current.current.modules.acquisition.activation?.revision ?? null;
        if (!generation || !connectionId || !acqRevision) throw new Error(t("run.reason.notConnected"));
        await api.acqStreamStart({ expected_revision: acqRevision, generation, connection_id: connectionId });
        await latestRef.current.acquisition.refresh();
      }),
      startProcessing: () => runWrapped(async () => {
        await startModule("processing");
        startedTargetsRef.current.add("engine");
        await latestRef.current.engine.refresh();
      }),
      startStimulation: () => runWrapped(async () => {
        await startModule("stimulation");
        startedTargetsRef.current.add("stimulation");
        await latestRef.current.runtimeControls.stimulation.refresh();
      }),
      startActuation: () => runWrapped(async () => {
        await startModule("actuation");
        startedTargetsRef.current.add("actuation");
        await latestRef.current.runtimeControls.actuation.refresh();
      }),
      stopEngine: async () => { await api.engineStop(); },
      stopStimulation: async () => { await api.moduleStop("stimulation"); },
      stopActuation: async () => { await api.moduleStop("actuation"); },
    });

    inFlightStartRef.current = run;
    try {
      const outcome = await run;
      if (!stoppingRef.current && !cancelRef.current) setFailures(outcome.failures);
    } finally {
      if (inFlightStartRef.current === run) inFlightStartRef.current = null;
      if (!stoppingRef.current) {
        await refreshAll();
        setProgress(null);
        setPhase("idle");
      }
    }
  }, [phase, t]);

  const stopSession = useCallback(async () => {
    if (stoppingRef.current) return;
    cancelRef.current = true;
    stoppingRef.current = true;
    setPhase("stopping");
    try {
      const errs = await executeSessionStop({
        readSnapshot: buildSnapshot,
        stopEngine: async () => { await api.engineStop(); startedTargetsRef.current.delete("engine"); },
        stopStimulation: async () => { await api.moduleStop("stimulation"); startedTargetsRef.current.delete("stimulation"); },
        stopActuation: async () => { await api.moduleStop("actuation"); startedTargetsRef.current.delete("actuation"); },
        waitForPendingStarts: async () => { if (inFlightStartRef.current) await inFlightStartRef.current.catch(() => {}); },
        refreshSnapshot: async () => {
          await refreshAll();
          const base = buildSnapshot();
          const [engRes, stimRes, actRes] = await Promise.allSettled([
            api.engineStatus(),
            api.stimulationStatus(),
            api.actuationStatus(),
          ]);
          const engActive = engRes.status === "fulfilled" && engRes.value
            ? Boolean(engRes.value.running || engRes.value.acquisition_alive || engRes.value.processor_alive)
            : base.engineRunning || base.sourceConnected || base.sourceReading || base.processingActive || startedTargetsRef.current.has("engine");
          const stimActive = stimRes.status === "fulfilled" && stimRes.value
            ? Boolean(stimRes.value.active || stimRes.value.process_alive || stimRes.value.connected)
            : base.stimulationActive || startedTargetsRef.current.has("stimulation");
          const actActive = actRes.status === "fulfilled" && actRes.value
            ? Boolean(actRes.value.active || actRes.value.process_alive || actRes.value.connected)
            : base.actuationActive || startedTargetsRef.current.has("actuation");
          return {
            ...base,
            engineRunning: engActive,
            sourceConnected: engActive && base.sourceConnected,
            sourceReading: engActive && base.sourceReading,
            processingActive: engActive && base.processingActive,
            stimulationActive: stimActive,
            actuationActive: actActive,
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
  }, []);

  const anyRunning =
    !!engine.data?.running ||
    !!(runtimeControls.stimulation.data?.active || runtimeControls.stimulation.data?.process_alive) ||
    !!(runtimeControls.actuation.data?.active || runtimeControls.actuation.data?.process_alive);

  return {
    phase, progress, failures, anyRunning, startSession, stopSession,
    dismissFailures: () => setFailures([]),
  };
}
