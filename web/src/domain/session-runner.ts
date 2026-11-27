/** Pure session orchestration state machine: sequential Engine chain + parallel outputs. */

export type SessionTaskId =
  | "engine"
  | "connect"
  | "read"
  | "processing"
  | "stimulation"
  | "actuation";

export interface SessionStepFailure {
  id: SessionTaskId;
  label: string;
  error: string;
}

export interface SessionRunnerSnapshot {
  engineRunning: boolean;
  acquisitionConfigured: boolean;
  sourceConnected: boolean;
  sourceReading: boolean;
  processingConfigured: boolean;
  processingActive: boolean;
  stimulationConfigured: boolean;
  stimulationActive: boolean;
  actuationConfigured: boolean;
  actuationActive: boolean;
}

export interface SessionRunnerDriver {
  readSnapshot: () => SessionRunnerSnapshot;
  labels: Record<SessionTaskId, string>;
  startEngine: () => Promise<void>;
  connectAcquisition: () => Promise<void>;
  startReading: () => Promise<void>;
  startProcessing: () => Promise<void>;
  startStimulation: () => Promise<void>;
  startActuation: () => Promise<void>;
  stopEngine: () => Promise<void>;
  stopStimulation: () => Promise<void>;
  stopActuation: () => Promise<void>;
  onProgress?: (progress: { done: number; total: number; current: string }) => void;
  isCancelled?: () => boolean;
}

export async function executeSessionStart(
  driver: SessionRunnerDriver,
): Promise<{ ok: boolean; failures: SessionStepFailure[] }> {
  const initial = driver.readSnapshot();
  const planned: SessionTaskId[] = [];
  if (!initial.engineRunning && (initial.acquisitionConfigured || initial.processingConfigured)) {
    planned.push("engine");
  }
  if (initial.acquisitionConfigured) {
    if (!initial.sourceConnected) planned.push("connect");
    if (!initial.sourceReading) planned.push("read");
  }
  if (initial.processingConfigured && !initial.processingActive) {
    planned.push("processing");
  }
  if (initial.stimulationConfigured && !initial.stimulationActive) {
    planned.push("stimulation");
  }
  if (initial.actuationConfigured && !initial.actuationActive) {
    planned.push("actuation");
  }

  if (planned.length === 0) return { ok: true, failures: [] };

  const total = planned.length;
  let done = 0;
  const activeLabels = new Set<string>();
  const failures: SessionStepFailure[] = [];
  const aborted = () => Boolean(driver.isCancelled?.());

  const report = () => {
    const current = [...activeLabels][0] ?? "";
    driver.onProgress?.({ done, total, current });
  };

  const runStep = async (id: SessionTaskId, fn: () => Promise<void>): Promise<boolean> => {
    if (aborted()) return false;
    const label = driver.labels[id];
    activeLabels.add(label);
    report();
    try {
      await fn();
      done += 1;
      return true;
    } catch (cause) {
      failures.push({
        id,
        label,
        error: cause instanceof Error ? cause.message : String(cause),
      });
      return false;
    } finally {
      activeLabels.delete(label);
      report();
    }
  };

  const engineChain = async () => {
    let snap = driver.readSnapshot();
    if (!snap.engineRunning && (snap.acquisitionConfigured || snap.processingConfigured)) {
      const ok = await runStep("engine", driver.startEngine);
      if (!ok) return;
      snap = driver.readSnapshot();
    }
    if (snap.acquisitionConfigured) {
      let connected = snap.sourceConnected;
      if (!connected) {
        connected = await runStep("connect", driver.connectAcquisition);
      }
      if (connected && !driver.readSnapshot().sourceReading) {
        await runStep("read", driver.startReading);
      }
    }
    snap = driver.readSnapshot();
    if (snap.processingConfigured && !snap.processingActive) {
      await runStep("processing", driver.startProcessing);
    }
  };

  const stimulationTrack = async () => {
    const snap = driver.readSnapshot();
    if (snap.stimulationConfigured && !snap.stimulationActive) {
      await runStep("stimulation", driver.startStimulation);
    }
  };

  const actuationTrack = async () => {
    const snap = driver.readSnapshot();
    if (snap.actuationConfigured && !snap.actuationActive) {
      await runStep("actuation", driver.startActuation);
    }
  };

  await Promise.all([engineChain(), stimulationTrack(), actuationTrack()]);
  return { ok: failures.length === 0 && !aborted(), failures };
}

export async function executeSessionStop(
  driver: Pick<SessionRunnerDriver, "readSnapshot" | "stopEngine" | "stopStimulation" | "stopActuation">,
): Promise<SessionStepFailure[]> {
  const snap = driver.readSnapshot();
  const failures: SessionStepFailure[] = [];
  const stopOne = async (id: SessionTaskId, label: string, active: boolean, fn: () => Promise<void>) => {
    if (!active) return;
    try {
      await fn();
    } catch (cause) {
      failures.push({ id, label, error: cause instanceof Error ? cause.message : String(cause) });
    }
  };
  await Promise.all([
    stopOne("stimulation", "Stimulation", snap.stimulationActive, driver.stopStimulation),
    stopOne("actuation", "Actuation", snap.actuationActive, driver.stopActuation),
    stopOne(
      "engine",
      "Engine",
      snap.engineRunning || snap.sourceConnected || snap.sourceReading || snap.processingActive,
      driver.stopEngine,
    ),
  ]);
  return failures;
}
