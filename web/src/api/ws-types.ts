/**
 * WebSocket message types for /api/v1/ws/results.
 *
 * Auto-generated from docs/openapi.json (omnibci/presentation/schemas/ws.py).
 * Do not edit manually — run `npm --workspace web run codegen`.
 */
import type { components } from "./rest-types";
import type { RuntimeSnapshot } from "./client";

type S = components["schemas"];

export type RuntimeStateChangedMessage = Omit<S["RuntimeStateChangedMessage"], "data"> & {
  data: RuntimeSnapshot;
};
export type TrialCompletedMessage = S["TrialCompletedMessage"];
export type StimulationAckMessage = S["StimulationAckMessage"];
export type ActuationFaultMessage = S["ActuationFaultMessage"];
export type ActuationStateMessage = S["ActuationStateMessage"];
export type PingMessage = S["PingMessage"];

export type WsMessage =
  | RuntimeStateChangedMessage
  | TrialCompletedMessage
  | StimulationAckMessage
  | ActuationFaultMessage
  | ActuationStateMessage
  | PingMessage;

const WS_EVENTS = new Set<string>([
  "RuntimeStateChanged",
  "TrialCompleted",
  "StimulationAck",
  "ActuationFault",
  "ActuationState",
  "Ping",
]);

/** Type guard for incoming raw JSON. */
export function isWsMessage(value: unknown): value is WsMessage {
  return (
    typeof value === "object" &&
    value !== null &&
    "event" in value &&
    typeof (value as { event: unknown }).event === "string" &&
    WS_EVENTS.has((value as { event: string }).event)
  );
}
