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
  stimulationStoppable?: boolean;
  actuationConfigured: boolean;
  actuationActive: boolean;
  actuationStoppable?: boolean;
  blocked?: Partial<Record<"acquisition" | "processing" | "stimulation" | "actuation", string | null>>;
}

export interface SessionRunnerDriver {
  readSnapshot: () => SessionRunnerSnapshot;
  labels: Record<SessionTaskId, string>;
  startEngine: () => Promise<void>;
  startProcessing: () => Promise<void>;
  connectAcquisition: () => Promise<void>;
  startReading: (requireProcessing: boolean) => Promise<void>;
  startStimulation: () => Promise<void>;
  startActuation: () => Promise<void>;
  stopEngine: () => Promise<void>;
  stopStimulation: () => Promise<void>;
  stopActuation: () => Promise<void>;
  onProgress?: (progress: { done: number; total: number; current: string }) => void;
  isCancelled?: () => boolean;
}

export interface SessionStopDriver
  extends Pick<SessionRunnerDriver, "readSnapshot" | "stopEngine" | "stopStimulation" | "stopActuation"> {
  labels: Pick<Record<SessionTaskId, string>, "engine" | "stimulation" | "actuation">;
  waitForPendingStarts?: () => Promise<boolean | void>;
  refreshSnapshot?: () => Promise<SessionRunnerSnapshot>;
}

export interface SessionSkippedStep {
  id: SessionTaskId;
  label: string;
}

export interface SessionStartResult {
  ok: boolean;
  planned: number;
  failures: SessionStepFailure[];
  skipped: SessionSkippedStep[];
}

export async function executeSessionStart(
  driver: SessionRunnerDriver,
): Promise<SessionStartResult> {
  const initial = driver.readSnapshot();
  const acqNeedsStart = initial.acquisitionConfigured && (!initial.sourceConnected || !initial.sourceReading);
  const acqCanRun = acqNeedsStart && !initial.blocked?.acquisition;
  const procNeedsStart = initial.processingConfigured && !initial.processingActive;
  const procCanRun = procNeedsStart && !initial.blocked?.processing;
  const stimNeedsStart = initial.stimulationConfigured && !initial.stimulationActive;
  const actNeedsStart = initial.actuationConfigured && !initial.actuationActive;

  const planned: SessionTaskId[] = [];
  if (!initial.engineRunning && (acqCanRun || procCanRun)) {
    planned.push("engine");
  }
  if (procNeedsStart) planned.push("processing");
  if (initial.acquisitionConfigured) {
    if (!initial.sourceConnected) planned.push("connect");
    if (!initial.sourceReading && !initial.blocked?.acquisition) planned.push("read");
  }
  if (stimNeedsStart) planned.push("stimulation");
  if (actNeedsStart) planned.push("actuation");

  if (planned.length === 0) return { ok: true, planned: 0, failures: [], skipped: [] };

  const total = planned.length;
  let done = 0;
  const activeLabels = new Set<string>();
  const failures: SessionStepFailure[] = [];
  const skipped: SessionSkippedStep[] = [];
  const aborted = () => Boolean(driver.isCancelled?.());

  const report = () => {
    const current = [...activeLabels][0] ?? "";
    driver.onProgress?.({ done, total, current });
  };

  const failStep = (id: SessionTaskId, error: string) => {
    failures.push({ id, label: driver.labels[id], error });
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
      failStep(id, cause instanceof Error ? cause.message : String(cause));
      return false;
    } finally {
      activeLabels.delete(label);
      report();
    }
  };

  const engineChain = async () => {
    let snap = driver.readSnapshot();
    const acqBlocked = snap.blocked?.acquisition ?? null;
    const procBlocked = snap.blocked?.processing ?? null;
    const acqEligible = snap.acquisitionConfigured && (!snap.sourceConnected || !snap.sourceReading) && !acqBlocked;
    const procEligible = snap.processingConfigured && !snap.processingActive && !procBlocked;

    if (!snap.engineRunning && (acqEligible || procEligible)) {
      const ok = await runStep("engine", driver.startEngine);
      if (!ok) {
        if (procBlocked && snap.processingConfigured && !snap.processingActive) failStep("processing", procBlocked);
        else if (snap.processingConfigured && !snap.processingActive) {
          skipped.push({ id: "processing", label: driver.labels.processing });
        }
        if (acqBlocked && snap.acquisitionConfigured && !snap.sourceConnected) failStep("connect", acqBlocked);
        else if (snap.acquisitionConfigured) {
          if (!snap.sourceConnected) skipped.push({ id: "connect", label: driver.labels.connect });
          if (!snap.sourceReading) skipped.push({ id: "read", label: driver.labels.read });
        }
        return;
      }
      snap = driver.readSnapshot();
    }

    if (aborted()) return;

    // Processing can wait for a source. It only receives samples read after attachment.
    const requireProcessing = initial.processingConfigured;
    let processingStarted = snap.processingActive;
    if (requireProcessing && !processingStarted) {
      const blockedNow = snap.blocked?.processing ?? null;
      if (blockedNow) failStep("processing", blockedNow);
      else processingStarted = await runStep("processing", driver.startProcessing);
      snap = driver.readSnapshot();
    }

    if (aborted() || !snap.acquisitionConfigured || snap.sourceReading) return;
    if (snap.blocked?.acquisition) {
      failStep(snap.sourceConnected ? "read" : "connect", snap.blocked.acquisition);
      return;
    }
    const connected = snap.sourceConnected || await runStep("connect", driver.connectAcquisition);
    if (!connected) {
      if (!aborted()) skipped.push({ id: "read", label: driver.labels.read });
      return;
    }
    if (aborted() || driver.readSnapshot().sourceReading) return;
    if (requireProcessing && !processingStarted) {
      skipped.push({ id: "read", label: driver.labels.read });
      return;
    }
    await runStep("read", () => driver.startReading(requireProcessing));
  };

  const stimulationTrack = async () => {
    const snap = driver.readSnapshot();
    if (snap.stimulationConfigured && !snap.stimulationActive) {
      const blockedNow = snap.blocked?.stimulation ?? null;
      if (blockedNow) failStep("stimulation", blockedNow);
      else await runStep("stimulation", driver.startStimulation);
    }
  };

  const actuationTrack = async () => {
    const snap = driver.readSnapshot();
    if (snap.actuationConfigured && !snap.actuationActive) {
      const blockedNow = snap.blocked?.actuation ?? null;
      if (blockedNow) failStep("actuation", blockedNow);
      else await runStep("actuation", driver.startActuation);
    }
  };

  await Promise.all([engineChain(), stimulationTrack(), actuationTrack()]);
  return { ok: failures.length === 0 && !aborted(), planned: total, failures, skipped };
}

export async function executeSessionStop(driver: SessionStopDriver): Promise<SessionStepFailure[]> {
  const failures: SessionStepFailure[] = [];
  const failedIds = new Set<SessionTaskId>();
  const stopActive = async (snap: SessionRunnerSnapshot) => {
    const stopOne = async (id: SessionTaskId, label: string, active: boolean, fn: () => Promise<void>) => {
      if (!active || failedIds.has(id)) return;
      try {
        await fn();
      } catch (cause) {
        failedIds.add(id);
        failures.push({ id, label, error: cause instanceof Error ? cause.message : String(cause) });
      }
    };
    await Promise.all([
      stopOne("stimulation", driver.labels.stimulation, snap.stimulationStoppable ?? snap.stimulationActive, driver.stopStimulation),
      stopOne("actuation", driver.labels.actuation, snap.actuationStoppable ?? snap.actuationActive, driver.stopActuation),
      stopOne(
        "engine",
        driver.labels.engine,
        snap.engineRunning || snap.sourceConnected || snap.sourceReading || snap.processingActive,
        driver.stopEngine,
      ),
    ]);
  };

  await stopActive(driver.readSnapshot());

  if (driver.waitForPendingStarts) {
    const waited = await driver.waitForPendingStarts();
    if (waited !== false) {
      const latest = driver.refreshSnapshot ? await driver.refreshSnapshot() : driver.readSnapshot();
      await stopActive(latest);
    }
  }

  return failures;
}
