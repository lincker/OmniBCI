/**
 * WebSocket message types for /api/v1/ws/results.
 *
 * Hand-written mirror of omnibci/presentation/schemas/ws.py (WsMessage union).
 * Kept manually because WebSocket payloads are not part of the OpenAPI spec;
 * the shape is protected on the server by the contract-freeze tests.
 * If schemas/ws.py changes, update this file in the same commit.
 *
 * Server → client only. The top-level `event` field is the discriminator.
 */

/** Engine decoded one trial in the current engine generation. */
interface TrialCompletedMessage {
  event: "TrialCompleted";
  generation: string;
  trial_number: number;
  processing_revision?: string | null;
  acquisition_revision?: string | null;
  target_id: number;
  event_id: number;
  confidence: number | null;
  forced: boolean;
  /** ISO 8601 UTC */
  produced_at: string;
}

/** Stimulation process acknowledged a command (relayed engine → WS). */
export interface StimulationAckMessage {
  event: "StimulationAck";
  command: string;
  trial_params: Record<string, unknown> | null;
  status: string;
  message: string | null;
}

/** Server heartbeat (~15 s). No payload — resets the client staleness timer. */
interface PingMessage {
  event: "Ping";
}

/** Session-scoped fault reported by the Actuation subsystem or link watchdog. */
export interface ActuationFaultMessage {
  event: "ActuationFault";
  code: string;
  source: string | null;
  command_id: string | null;
  target_id: number | null;
  message: string | null;
  quarantined: boolean;
  session: string | null;
  /** ISO 8601 UTC */
  received_at: string;
}

/** Latest non-duplicate device state published by the Actuation subsystem. */
export interface ActuationStateMessage {
  event: "ActuationState";
  state: Record<string, unknown>;
  session: string | null;
  /** ISO 8601 UTC */
  received_at: string;
}

/** Event-driven runtime state projection push ordered by (instance_id, revision). */
export interface RuntimeStateChangedMessage {
  event: "RuntimeStateChanged";
  data: import("./client").RuntimeSnapshot;
}

type WsMessage =
  | RuntimeStateChangedMessage
  | TrialCompletedMessage
  | StimulationAckMessage
  | ActuationFaultMessage
  | ActuationStateMessage
  | PingMessage;

/** Type guard for incoming raw JSON. */
export function isWsMessage(value: unknown): value is WsMessage {
  return (
    typeof value === "object" &&
    value !== null &&
    "event" in value &&
    ["TrialCompleted", "StimulationAck", "ActuationFault", "ActuationState", "RuntimeStateChanged", "Ping"].includes(
      (value as { event: string }).event,
    )
  );
}
