/** Shared HTTP guard logic and request cancellation registry for host adapters. */

const requests = new Set<AbortController>();

export function trackRequest(controller: AbortController): () => void {
  requests.add(controller);
  return () => {
    requests.delete(controller);
  };
}

export function abortPendingRequests(): void {
  requests.forEach((request) => request.abort());
  requests.clear();
}

export interface GuardHooks {
  isBypassError?: (cause: unknown) => boolean;
  onUnauthorized?: () => never;
  verifyAfterConsume?: () => boolean;
}

export async function executeGuardedFetch<T>(
  url: string,
  path: string,
  options: RequestInit,
  headers: Headers,
  consume: (response: Response) => Promise<T>,
  hooks: GuardHooks = {},
): Promise<T> {
  if (!path.startsWith("/api/v1/") || path.includes("\\")) {
    throw new Error("Invalid API path.");
  }
  const controller = new AbortController();
  const untrack = trackRequest(controller);
  const abort = () => controller.abort();
  options.signal?.addEventListener("abort", abort, { once: true });
  if (options.signal?.aborted) abort();
  const timeout = setTimeout(abort, 60_000);
  try {
    const response = await fetch(url, {
      ...options,
      headers,
      signal: controller.signal,
      redirect: "error",
    });
    if (controller.signal.aborted) {
      throw new DOMException("The request was cancelled.", "AbortError");
    }
    if (response.status === 401 && hooks.onUnauthorized) {
      hooks.onUnauthorized();
    }
    const result = await consume(response);
    if (controller.signal.aborted || (hooks.verifyAfterConsume && !hooks.verifyAfterConsume())) {
      throw new DOMException("The server connection changed or the request was cancelled.", "AbortError");
    }
    return result;
  } catch (cause) {
    if (hooks.isBypassError?.(cause)) throw cause;
    if (options.method && !["GET", "HEAD"].includes(options.method.toUpperCase())) {
      throw new Error(
        "The request was interrupted. The server may have applied the change; check its current state before retrying.",
      );
    }
    throw cause;
  } finally {
    clearTimeout(timeout);
    options.signal?.removeEventListener("abort", abort);
    untrack();
  }
}
