/** React hook binding pure session orchestration to live OmniBCI APIs and state. */
import { useCallback, useRef, useState } from "react";
import { api, ApiError } from "../../api/client";
import type { ConfigurationModule } from "../../api/plugin-config";
import { runtimeConfigApi } from "../../api/runtime-config";
import type { ConsoleContextValue } from "../../app/ConsoleProvider";
import { executeSessionStart, executeSessionStop, type SessionStepFailure } from "../../domain/session-runner";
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

  const buildSnapshot = () => {
    const ctx = latestRef.current;
    const hasSlot = (mod: ConfigurationModule, slot: string) =>
      currentBindings(mod, ctx.current.entries, ctx.current.filterOrder, ctx.current.modules[mod].activation).some(
        (b) => b.slot === slot,
      );
    const stimData = ctx.runtimeControls.stimulation.data;
    const actData = ctx.runtimeControls.actuation.data;
    return {
      engineRunning: !!ctx.engine.data?.running,
      acquisitionConfigured: hasSlot("acquisition", "acquisition.source"),
      sourceConnected: !!ctx.acquisition.data?.connected,
      sourceReading: !!ctx.acquisition.data?.streaming,
      processingConfigured:
        hasSlot("processing", "processing.decoder") && hasSlot("processing", "processing.epoch_detector"),
      processingActive: !!ctx.engine.data?.processor_alive,
      stimulationConfigured: hasSlot("stimulation", "stimulation.paradigm"),
      stimulationActive: Boolean(stimData?.active || stimData?.process_alive || stimData?.connected),
      actuationConfigured: hasSlot("actuation", "actuation.effector"),
      actuationActive: Boolean(actData?.active || actData?.process_alive || actData?.connected),
    };
  };

  const startModule = async (mod: "processing" | "stimulation" | "actuation") => {
    const ctx = latestRef.current;
    const config = ctx.current.request(mod);
    const result = await ctx.runtime.execute(
      mod,
      config,
      (body) => api.moduleStart(mod, body),
      (op) => ctx.current.acknowledge(mod, config, op.target_revisions[mod]),
    );
    if (result.status !== "succeeded") throw new Error(result.error ?? `${mod} startup failed.`);
  };

  const startSession = useCallback(async () => {
    if (phase !== "idle") return;
    cancelRef.current = false;
    setFailures([]);
    setPhase("starting");
    let connectionId = latestRef.current.acquisition.data?.connection_id ?? null;
    let generation = latestRef.current.runtime.status?.generation ?? null;
    let acqRevision = latestRef.current.current.modules.acquisition.activation?.revision ?? null;

    try {
      const outcome = await executeSessionStart({
        readSnapshot: buildSnapshot,
        labels: {
          engine: t("run.startEngine"),
          connect: t("run.connect"),
          read: t("run.startReading"),
          processing: t("run.startProcessing"),
          stimulation: t("run.launchStimulation"),
          actuation: t("run.startActuation"),
        },
        isCancelled: () => cancelRef.current,
        onProgress: (next) => setProgress(next),
        startEngine: async () => {
          try {
            await api.engineStart();
            const [rt] = await Promise.all([
              api.engineStatus(),
              latestRef.current.runtime.refresh(),
              latestRef.current.engine.refresh(),
            ]);
            if (!rt?.running) throw new Error("Engine did not enter running state.");
            generation = latestRef.current.runtime.status?.generation ?? (await runtimeConfigApi.status())?.generation ?? null;
          } catch (cause) {
            throw new Error(formatErr(cause));
          }
        },
        connectAcquisition: async () => {
          try {
            const ctx = latestRef.current;
            const config = ctx.current.request("acquisition");
            const op = await ctx.runtime.execute("acquisition", config, api.acqConnect, (res) => {
              acqRevision = res.target_revisions.acquisition;
              ctx.current.acknowledge("acquisition", config, res.target_revisions.acquisition);
            });
            if (op.status !== "succeeded") throw new Error(op.error ?? "Source connection failed.");
            const status = await api.acquisitionStatus();
            connectionId = status?.connection_id ?? null;
            await ctx.acquisition.refresh();
          } catch (cause) {
            throw new Error(formatErr(cause));
          }
        },
        startReading: async () => {
          try {
            if (!generation) {
              const st = await runtimeConfigApi.status();
              generation = st?.generation ?? null;
            }
            if (!connectionId) {
              const acq = await api.acquisitionStatus();
              connectionId = acq?.connection_id ?? null;
            }
            if (!acqRevision) {
              acqRevision = latestRef.current.current.modules.acquisition.activation?.revision ?? null;
            }
            if (!generation || !connectionId || !acqRevision) {
              throw new Error(t("run.reason.notConnected"));
            }
            await api.acqStreamStart({
              expected_revision: acqRevision,
              generation,
              connection_id: connectionId,
            });
            await latestRef.current.acquisition.refresh();
          } catch (cause) {
            throw new Error(formatErr(cause));
          }
        },
        startProcessing: async () => {
          try {
            await startModule("processing");
            await latestRef.current.engine.refresh();
          } catch (cause) {
            throw new Error(formatErr(cause));
          }
        },
        startStimulation: async () => {
          try {
            await startModule("stimulation");
            await latestRef.current.runtimeControls.stimulation.refresh();
          } catch (cause) {
            throw new Error(formatErr(cause));
          }
        },
        startActuation: async () => {
          try {
            await startModule("actuation");
            await latestRef.current.runtimeControls.actuation.refresh();
          } catch (cause) {
            throw new Error(formatErr(cause));
          }
        },
        stopEngine: async () => { await api.engineStop(); },
        stopStimulation: async () => { await api.moduleStop("stimulation"); },
        stopActuation: async () => { await api.moduleStop("actuation"); },
      });
      setFailures(outcome.failures);
    } finally {
      await refreshAll();
      setProgress(null);
      setPhase("idle");
    }
  }, [phase, t]);

  const stopSession = useCallback(async () => {
    cancelRef.current = true;
    setPhase("stopping");
    try {
      const errs = await executeSessionStop({
        readSnapshot: buildSnapshot,
        stopEngine: async () => { await api.engineStop(); },
        stopStimulation: async () => { await api.moduleStop("stimulation"); },
        stopActuation: async () => { await api.moduleStop("actuation"); },
      });
      setFailures(errs);
    } finally {
      await refreshAll();
      setProgress(null);
      setPhase("idle");
    }
  }, []);

  const snap = {
    engineRunning: !!engine.data?.running,
    stimActive: !!(runtimeControls.stimulation.data?.active || runtimeControls.stimulation.data?.process_alive),
    actActive: !!(runtimeControls.actuation.data?.active || runtimeControls.actuation.data?.process_alive),
  };
  const anyRunning = snap.engineRunning || snap.stimActive || snap.actActive;

  return {
    phase,
    progress,
    failures,
    anyRunning,
    startSession,
    stopSession,
    dismissFailures: () => setFailures([]),
  };
}
