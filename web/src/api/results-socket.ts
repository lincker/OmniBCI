/** Live results transport delegating to the active PlatformHost. */
import { getPlatformHost, type ResultsEvent, type ResultsSubscription } from "../platform";

export type ResultsSocket = ResultsSubscription;

/** Transport only; reconnect and snapshot recovery remain in useResultsFeed. */
export function openResultsSocket(listener: (event: ResultsEvent) => void): ResultsSocket {
  return getPlatformHost().subscribeResults(listener);
}
