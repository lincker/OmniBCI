/** Live results and revisioned runtime state: REST snapshots reconcile WebSocket pushes. */
import { useEffect, useRef, useState } from "react";
import { api, errorMessage, type RuntimeSnapshot, type StimulationStatus, type Trial } from "../api/client";
import {
  isWsMessage,
  type ActuationFaultMessage,
  type ActuationStateMessage,
  type StimulationAckMessage,
} from "../api/ws-types";
import { openResultsSocket, type ResultsSocket } from "../api/results-socket";

type ConnectionState = "connecting" | "open" | "closed";

export interface RuntimeSnapshotState {
  snapshot: RuntimeSnapshot | null;
  epoch: number;
}

/** Reconcile incoming REST GET or WS push snapshots strictly by (instance_id, revision). */
export function reconcileRuntimeSnapshot(
  current: RuntimeSnapshotState,
  incoming: RuntimeSnapshot,
  source: "push" | "get",
  requestEpoch?: number,
): { next: RuntimeSnapshotState; accepted: boolean; instanceChanged: boolean } {
  if (source === "get" && requestEpoch !== undefined && requestEpoch < current.epoch) {
    return { next: current, accepted: false, instanceChanged: false };
  }
  const previous = current.snapshot;
  if (previous === null) {
    return {
      next: { snapshot: incoming, epoch: current.epoch },
      accepted: true,
      instanceChanged: false,
    };
  }
  if (incoming.instance_id !== previous.instance_id) {
    return {
      next: { snapshot: incoming, epoch: current.epoch + 1 },
      accepted: true,
      instanceChanged: true,
    };
  }
  if (incoming.revision <= previous.revision) {
    return { next: current, accepted: false, instanceChanged: false };
  }
  return {
    next: { snapshot: incoming, epoch: current.epoch },
    accepted: true,
    instanceChanged: false,
  };
}

export interface ResultsFeed {
  connection: ConnectionState;
  generation: string | null;
  trials: Trial[];
  acks: StimulationAckMessage[];
  stimulationStatus: StimulationStatus | null;
  runtimeSnapshot: RuntimeSnapshot | null;
  runtimeObservationSeq: number;
  runtimeError: Error | null;
  instanceVersion: number;
  refreshRuntimeSnapshot: () => Promise<RuntimeSnapshot | null>;
  markRuntimeWriteStart: () => number;
  actuationFault: ActuationFaultMessage | null;
  actuationState: ActuationStateMessage | null;
  error: string | null;
}

export const MAX_ACKS = 50;
export const MAX_TRIALS = 200;
const STALE_AFTER_MS = 45_000;
const SNAPSHOT_INTERVAL_MS = 5_000;

export function useResultsFeed(enabled = true): ResultsFeed {
  const [connection, setConnection] = useState<ConnectionState>("connecting");
  const [generation, setGeneration] = useState<string | null>(null);
  const [trials, setTrials] = useState<Trial[]>([]);
  const [acks, setAcks] = useState<StimulationAckMessage[]>([]);
  const [runtimeSnapshot, setRuntimeSnapshot] = useState<RuntimeSnapshot | null>(null);
  const [runtimeObservationSeq, setRuntimeObservationSeq] = useState(0);
  const [runtimeError, setRuntimeError] = useState<Error | null>(null);
  const [instanceVersion, setInstanceVersion] = useState(0);
  const [actuationFault, setActuationFault] = useState<ActuationFaultMessage | null>(null);
  const [actuationState, setActuationState] = useState<ActuationStateMessage | null>(null);
  const [error, setError] = useState<string | null>(null);
  const observationSequenceRef = useRef(0);
  const currentObservationSeqRef = useRef(0);
  const [refreshHolder] = useState<{ fn: () => Promise<RuntimeSnapshot | null> }>(() => ({
    fn: async () => null,
  }));
  const [refreshRuntimeSnapshot] = useState<() => Promise<RuntimeSnapshot | null>>(
    () => () => refreshHolder.fn(),
  );
  const [markRuntimeWriteStart] = useState<() => number>(
    () => () => ++observationSequenceRef.current,
  );

  useEffect(() => {
    if (!enabled) {
      setConnection("closed");
      refreshHolder.fn = async () => null;
      return;
    }
    let alive = true;
    let ws: ResultsSocket | null = null;
    let socketOpen = false;
    let socketGeneration = 0;
    let snapshotGeneration = 0;
    let currentGeneration: string | null = null;
    let currentTrials = new Map<number, Trial>();
    let runtimeState: RuntimeSnapshotState = { snapshot: null, epoch: 0 };
    let runtimeFetchSequence = 0;
    let backoff = 1000;
    let reconnectTimer: ReturnType<typeof setTimeout>;
    let lastMsgAt = Date.now();

    const publish = () => {
      setGeneration(currentGeneration);
      const retained = [...currentTrials.values()].sort((a, b) => a.trial_number - b.trial_number).slice(-MAX_TRIALS);
      currentTrials = new Map(retained.map((trial) => [trial.trial_number, trial]));
      setTrials(retained);
    };
    const resync = async () => {
      const request = ++snapshotGeneration;
      try {
        const snapshot = await api.results();
        if (!alive || request !== snapshotGeneration || !snapshot) return;
        if (snapshot.generation !== currentGeneration) {
          currentGeneration = snapshot.generation;
          currentTrials = new Map();
        }
        // Retain increments received while this snapshot was in flight.
        for (const trial of snapshot.trials) {
          if (trial.generation === currentGeneration) currentTrials.set(trial.trial_number, trial);
        }
        publish();
        setError(null);
      } catch (cause) {
        if (alive && request === snapshotGeneration) setError(errorMessage(cause));
      }
    };
    const applyRuntimeSnapshot = (
      incoming: RuntimeSnapshot,
      source: "push" | "get",
      requestEpoch: number | undefined,
      startedSeq: number,
    ): RuntimeSnapshot | null => {
      const { next, accepted, instanceChanged } = reconcileRuntimeSnapshot(
        runtimeState,
        incoming,
        source,
        requestEpoch,
      );
      if (!accepted) {
        const previous = runtimeState.snapshot;
        if (
          previous !== null
          && incoming.instance_id === previous.instance_id
          && incoming.revision === previous.revision
          && (source === "push" || (requestEpoch ?? runtimeState.epoch) >= runtimeState.epoch)
          && startedSeq > currentObservationSeqRef.current
        ) {
          currentObservationSeqRef.current = startedSeq;
          setRuntimeObservationSeq(startedSeq);
        }
        return runtimeState.snapshot;
      }
      const previousGeneration = runtimeState.snapshot?.runtime?.generation ?? null;
      const hadSnapshot = runtimeState.snapshot !== null;
      runtimeState = next;
      currentObservationSeqRef.current = startedSeq;
      if (source === "push") runtimeFetchSequence += 1;
      setRuntimeSnapshot(incoming);
      setRuntimeObservationSeq(startedSeq);
      setRuntimeError(null);
      if (instanceChanged) {
        setInstanceVersion((count) => count + 1);
        setActuationFault(null);
        setActuationState(null);
        if (socketOpen) void resync();
      } else if (
        socketOpen &&
        hadSnapshot &&
        incoming.runtime &&
        incoming.runtime.generation !== previousGeneration
      ) {
        void resync();
      }
      return incoming;
    };
    const fetchRuntimeSnapshot = async (): Promise<RuntimeSnapshot | null> => {
      const requestEpoch = runtimeState.epoch;
      const sequence = ++runtimeFetchSequence;
      const startedSeq = ++observationSequenceRef.current;
      try {
        const snapshot = await api.runtimeSnapshot();
        if (!alive || !snapshot || requestEpoch < runtimeState.epoch) return null;
        return applyRuntimeSnapshot(snapshot, "get", requestEpoch, startedSeq);
      } catch (cause) {
        if (alive && sequence === runtimeFetchSequence && requestEpoch >= runtimeState.epoch) {
          setRuntimeError(cause instanceof Error ? cause : new Error(errorMessage(cause)));
        }
        return null;
      }
    };
    refreshHolder.fn = fetchRuntimeSnapshot;

    // Also observe engine restarts when no decoded trial has arrived yet.
    const snapshotTimer = setInterval(() => {
      if (socketOpen && Date.now() - lastMsgAt > STALE_AFTER_MS) ws?.close();
      else void resync();
    }, SNAPSHOT_INTERVAL_MS);

    const connect = () => {
      const socket = ++socketGeneration;
      socketOpen = false;
      setConnection("connecting");
      ws = openResultsSocket((event) => {
        if (!alive || socket !== socketGeneration) return;
        if (event.type === "open") {
          socketOpen = true;
          backoff = 1000;
          lastMsgAt = Date.now();
          // Reject any GET initiated before this socket opened/reconnected.
          runtimeState = { snapshot: runtimeState.snapshot, epoch: runtimeState.epoch + 1 };
          setConnection("open");
          void fetchRuntimeSnapshot();
          void resync();
          return;
        }
        if (event.type === "error") { ws?.close(); return; }
        if (event.type === "closed") {
          socketOpen = false;
          snapshotGeneration += 1;
          clearTimeout(reconnectTimer);
          setConnection("closed");
          reconnectTimer = setTimeout(connect, backoff);
          backoff = Math.min(backoff * 2, 10_000);
          return;
        }
        lastMsgAt = Date.now();
        let msg: unknown;
        try { msg = JSON.parse(event.data ?? ""); } catch { return; }
        if (!isWsMessage(msg)) return;
        switch (msg.event) {
          case "TrialCompleted": {
            if (msg.generation !== currentGeneration) {
              void resync();
              break;
            }
            if (currentTrials.has(msg.trial_number)) break;
            currentTrials.set(msg.trial_number, {
              generation: msg.generation,
              trial_number: msg.trial_number,
              processing_revision: msg.processing_revision ?? null,
              acquisition_revision: msg.acquisition_revision ?? null,
              target_id: msg.target_id,
              event_id: msg.event_id,
              confidence: msg.confidence,
              forced: msg.forced,
              produced_at: msg.produced_at,
            });
            publish();
            break;
          }
          case "StimulationAck":
            setAcks((previous) => [msg, ...previous].slice(0, MAX_ACKS));
            break;
          case "RuntimeStateChanged":
            applyRuntimeSnapshot(msg.data, "push", undefined, ++observationSequenceRef.current);
            break;
          case "ActuationFault":
            setActuationFault(msg);
            break;
          case "ActuationState":
            setActuationState(msg);
            break;
          case "Ping":
            break;
        }
      });
    };

    connect();
    void fetchRuntimeSnapshot();
    return () => {
      alive = false;
      refreshHolder.fn = async () => null;
      clearTimeout(reconnectTimer);
      clearInterval(snapshotTimer);
      ws?.close();
    };
  }, [enabled]);

  return {
    connection,
    generation,
    trials,
    acks,
    stimulationStatus: runtimeSnapshot?.stimulation ?? null,
    runtimeSnapshot,
    runtimeObservationSeq,
    runtimeError,
    instanceVersion,
    refreshRuntimeSnapshot,
    markRuntimeWriteStart,
    actuationFault,
    actuationState,
    error,
  };
}
