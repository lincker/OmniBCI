import { useCallback, useEffect, useReducer, useRef, useState } from "react";
import {
  api,
  ApiError,
  errorMessage,
  type AcquisitionPreview as Preview,
  type AcquisitionPreviewChunk,
} from "../../api/client";
import {
  formatPreviewValidationError,
  inspectPreviewChunkMatches,
  parsePreviewInteger,
  parsePreviewSelection,
  previewChunkMatchesCapture,
  previewValueKey,
  PreviewValidationError,
  type PreviewForm,
  type PreviewMatch,
  type PreviewValidationErrorDescriptor,
} from "../../domain/acquisition-preview";
import {
  PreviewStatusUnavailableError,
  usePreviewPoll,
  type PreviewReaders,
} from "../../hooks/useAcquisitionPreview";
import { useI18n, type Translate, type TranslationKey } from "../../i18n";
import "./AcquisitionPreview.css";

export { parsePreviewSelection, previewValueKey, type PreviewForm };

type LocalizablePreviewError =
  | { kind: "validation"; descriptor: PreviewValidationErrorDescriptor }
  | { kind: "key"; key: TranslationKey }
  | { kind: "message"; message: string };

function renderPreviewError(error: LocalizablePreviewError, t: Translate): string {
  if (error.kind === "validation") return formatPreviewValidationError(error.descriptor, t);
  if (error.kind === "key") return t(error.key);
  return error.message;
}

function toPreviewError(cause: unknown): LocalizablePreviewError {
  if (cause instanceof PreviewValidationError) {
    return { kind: "validation", descriptor: cause.descriptor };
  }
  return { kind: "message", message: errorMessage(cause) };
}

type Context = PreviewReaders & {
  generation: string;
  revision: string;
  connectionId: string | null;
  streaming: boolean;
  disabled: boolean;
};

type SearchCoverage = { searched: number; total: number; unavailable: number[] };

type PreviewSearchState = {
  scope: "current" | "all";
  channel: string;
  query: string;
  matches: PreviewMatch[] | null;
  active: number;
  error: TranslationKey | null;
  busy: boolean;
  coverage: SearchCoverage | null;
};

type PreviewSearchAction =
  | { type: "setScope"; scope: "current" | "all"; resetChannel: boolean }
  | { type: "setChannel"; channel: string }
  | { type: "setQuery"; query: string }
  | { type: "clear" }
  | { type: "reset" }
  | { type: "start" }
  | { type: "error"; error: TranslationKey }
  | { type: "finish"; matches: PreviewMatch[]; coverage: SearchCoverage | null }
  | { type: "navigate"; index: number };

const INITIAL_SEARCH_STATE: PreviewSearchState = {
  scope: "current",
  channel: "all",
  query: "",
  matches: null,
  active: 0,
  error: null,
  busy: false,
  coverage: null,
};

function clearSearchResults(state: PreviewSearchState): PreviewSearchState {
  return { ...state, matches: null, active: 0, error: null, coverage: null, busy: false };
}

function previewSearchReducer(state: PreviewSearchState, action: PreviewSearchAction): PreviewSearchState {
  switch (action.type) {
    case "setScope":
      return {
        ...clearSearchResults(state),
        scope: action.scope,
        channel: action.resetChannel ? "all" : state.channel,
      };
    case "setChannel":
      return { ...clearSearchResults(state), channel: action.channel };
    case "setQuery":
      return { ...clearSearchResults(state), query: action.query };
    case "clear":
      return { ...clearSearchResults(state), query: "" };
    case "reset":
      return clearSearchResults(state);
    case "start":
      return { ...clearSearchResults(state), busy: true };
    case "error":
      return { ...clearSearchResults(state), error: action.error };
    case "finish":
      return { ...state, matches: action.matches, active: 0, coverage: action.coverage, busy: false, error: null };
    case "navigate":
      return { ...state, active: action.index };
  }
}

function usePreviewChunkSearch(
  chunk: AcquisitionPreviewChunk,
  snapshot: Preview | undefined,
  readChunk: typeof api.acqPreviewChunk,
  onSelectChunk: ((chunk: AcquisitionPreviewChunk) => void) | undefined,
) {
  const [state, dispatch] = useReducer(previewSearchReducer, INITIAL_SEARCH_STATE);
  const request = useRef(0);
  useEffect(() => () => { request.current += 1; }, []);

  const setScope = (nextScope: "current" | "all") => {
    request.current += 1;
    const resetChannel = nextScope === "current"
      && state.channel !== "all"
      && !chunk.row_indices.includes(Number(state.channel));
    dispatch({ type: "setScope", scope: nextScope, resetChannel });
  };

  const setChannel = (channel: string) => {
    request.current += 1;
    dispatch({ type: "setChannel", channel });
  };

  const setQuery = (query: string) => {
    request.current += 1;
    dispatch({ type: "setQuery", query });
  };

  const clear = () => {
    request.current += 1;
    dispatch({ type: "clear" });
  };

  const search = async () => {
    request.current += 1;
    const ticket = request.current;
    const key = previewValueKey(state.query);
    if (key === null) {
      dispatch({ type: "error", error: "preview.error.invalidSearchValue" });
      return;
    }
    const found: PreviewMatch[] = [];
    if (state.scope === "all") {
      if (!snapshot?.capture_id || snapshot.generation !== chunk.generation || snapshot.capture_id !== chunk.capture_id) {
        dispatch({ type: "error", error: "preview.error.windowUnavailable" });
        return;
      }
      const window = snapshot.chunks.slice(-snapshot.limits.max_chunks);
      const unavailable: number[] = [];
      dispatch({ type: "start" });
      for (let start = 0; start < window.length; start += 4) {
        const batch = window.slice(start, start + 4);
        const results = await Promise.allSettled(batch.map(async (item) =>
          readChunk(chunk.generation, chunk.capture_id, item.sequence_id)));
        if (ticket !== request.current) return;
        results.forEach((result, index) => {
          const value = result.status === "fulfilled" ? result.value : null;
          if (!previewChunkMatchesCapture(value, chunk, batch[index].sequence_id)) {
            unavailable.push(batch[index].sequence_id);
          } else {
            found.push(...inspectPreviewChunkMatches(value, key, state.channel));
          }
        });
      }
      dispatch({
        type: "finish",
        matches: found,
        coverage: { searched: window.length - unavailable.length, total: window.length, unavailable },
      });
    } else {
      found.push(...inspectPreviewChunkMatches(chunk, key, state.channel));
      dispatch({ type: "finish", matches: found, coverage: null });
    }
    if (found.length) onSelectChunk?.(found[0].chunk);
  };

  const navigate = (index: number) => {
    dispatch({ type: "navigate", index });
    if (state.matches?.[index]) onSelectChunk?.(state.matches[index].chunk);
  };

  return { state, setScope, setChannel, setQuery, clear, search, navigate };
}

export function PreviewChunkTable({ chunk, snapshot, onSelectChunk, readChunk = api.acqPreviewChunk }: {
  chunk: AcquisitionPreviewChunk;
  snapshot?: Preview;
  onSelectChunk?: (chunk: AcquisitionPreviewChunk) => void;
  readChunk?: typeof api.acqPreviewChunk;
}) {
  const { t } = useI18n();
  const descriptor = chunk.descriptor;
  const { state, setScope, setChannel, setQuery, clear, search, navigate } = usePreviewChunkSearch(
    chunk,
    snapshot,
    readChunk,
    onSelectChunk,
  );
  const { scope, channel, query, matches, active, error, busy, coverage } = state;
  const currentCell = useRef<HTMLTableCellElement>(null);
  const selected = matches?.[active];
  const highlighted = new Set(matches?.filter((match) => match.chunk.sequence_id === chunk.sequence_id)
    .map(({ row, column }) => `${row}:${column}`));
  const rows = scope === "all" && snapshot
    ? [...new Set(snapshot.chunks.flatMap((item) => item.row_indices).concat(chunk.row_indices))].sort((a, b) => a - b)
    : chunk.row_indices;
  const rowLabel = (row: number) => {
    const channelMeta = descriptor?.channels.find((item) => item.index === row);
    return `${row}: ${row === chunk.trigger_row_index ? t("preview.trigger")
      : `${channelMeta?.name ?? t("preview.unknownChannel")} (${channelMeta?.unit ?? t("preview.unknownUnit")})`}`;
  };
  useEffect(() => {
    const cell = currentCell.current;
    const container = cell?.closest(".preview-table");
    if (!cell || !container) return;
    const bounds = container.getBoundingClientRect();
    const target = cell.getBoundingClientRect();
    const left = bounds.left + (cell.parentElement?.querySelector("th")?.getBoundingClientRect().width ?? 0);
    const top = bounds.top + (container.querySelector("thead")?.getBoundingClientRect().height ?? 0);
    container.scrollBy({
      left: target.left < left || target.right > bounds.right ? target.left - left : 0,
      top: target.top < top || target.bottom > bounds.bottom ? target.top - top : 0,
    });
  }, [matches, active, chunk]);

  const sampleRange = chunk.sample_count
    ? t("preview.sampleRange", { start: chunk.sample_start, end: chunk.sample_start + chunk.sample_count - 1 })
    : t("preview.noSamples");

  return <div className="preview-detail">
    <p><strong>{t("preview.chunkHeading", { id: chunk.sequence_id })}</strong> · {chunk.original_shape.join(" × ")} / {chunk.dtype}</p>
    <p className="meta">
      {t("preview.capturedSelection", { rows: chunk.row_indices.length, samples: chunk.sample_count })}
      {" "}
      {t("preview.rowsAndSamples", { rows: chunk.row_indices.join(", "), range: sampleRange })}
    </p>
    <p className="meta">{t("preview.boundedNotice")}</p>
    <form className="actions preview-search" aria-label={t("preview.searchFormLabel")}
      onSubmit={(event) => { event.preventDefault(); void search(); }}>
      <label className="control">{t("preview.searchScope")}<select aria-label={t("preview.searchScopeLabel")} value={scope}
        onChange={(event) => setScope(event.target.value as "current" | "all")}>
        <option value="current">{t("preview.scopeCurrent")}</option>
        <option value="all" disabled={!snapshot || !onSelectChunk}>
          {snapshot ? t("preview.scopeAllWithLimit", { max: snapshot.limits.max_chunks }) : t("preview.scopeAll")}
        </option>
      </select></label>
      <label className="control">{t("preview.searchChannel")}<select aria-label={t("preview.searchChannelLabel")} value={channel}
        onChange={(event) => setChannel(event.target.value)}>
        <option value="all">{t("preview.allCapturedRows")}</option>
        {rows.map((row) => <option key={row} value={String(row)}>{rowLabel(row)}</option>)}
      </select></label>
      <label className="control">{t("preview.searchEquals")}<input aria-label={t("preview.searchEqualsLabel")} value={query} maxLength={128}
        placeholder={t("preview.searchPlaceholder")} onChange={(event) => setQuery(event.target.value)} /></label>
      <div className="preview-search-actions">
        <button type="submit" disabled={busy || (scope === "current" ? chunk.sample_count === 0 : !snapshot?.chunks.length)}>
          {busy ? t("preview.searching") : t("preview.searchAction")}</button>
        <button type="button" onClick={clear}>{t("preview.clearAction")}</button>
      </div>
    </form>
    <p className="meta">{t(scope === "all" ? "preview.searchHelpAll" : "preview.searchHelpCurrent")}</p>
    {error && <p className="error" role="alert">{t(error)}</p>}
    {busy && <p role="status">{t("preview.searchingRetained")}</p>}
    {coverage && <p role="status">
      {t("preview.searchedCoverage", { searched: coverage.searched, total: coverage.total })}
      {coverage.unavailable.length > 0 && t("preview.partialCoverage", {
        chunks: coverage.unavailable.map((id) => `#${id}`).join(", "),
      })}
    </p>}
    {matches && <div className="actions preview-search-results">
      <span role="status">
        {t(matches.length === 1 ? "preview.matchOne" : "preview.matchMany", { count: matches.length })}
        {selected
          ? t("preview.matchDetail", {
            current: active + 1,
            total: matches.length,
            chunk: selected.chunk.sequence_id,
            row: rowLabel(selected.row),
            sample: selected.chunk.sample_start + selected.column,
          })
          : t(scope === "all" ? "preview.matchNoneAll" : "preview.matchNoneCurrent")}
      </span>
      {selected && <div className="preview-search-actions">
        <button type="button" disabled={matches.length < 2}
          onClick={() => navigate((active + matches.length - 1) % matches.length)}>{t("preview.previousMatch")}</button>
        <button type="button" disabled={matches.length < 2}
          onClick={() => navigate((active + 1) % matches.length)}>{t("preview.nextMatch")}</button>
      </div>}
    </div>}
    {chunk.sample_count === 0 ? <p role="status">{t("preview.noSamplesInRange")}</p>
      : <div className="preview-table" tabIndex={0} role="region" aria-label={t("preview.capturedValuesLabel")}>
        <table><thead><tr><th scope="col">{t("preview.rowChannelHeader")}</th>
          {Array.from({ length: chunk.sample_count }, (_, i) => <th scope="col" key={i}>{chunk.sample_start + i}</th>)}
        </tr></thead><tbody>{chunk.row_indices.map((row, index) => {
          return <tr key={row}><th scope="row">{rowLabel(row)}</th>
          {chunk.values[index].map((value, column) => {
            const current = selected?.chunk.sequence_id === chunk.sequence_id && selected.row === row && selected.column === column;
            return <td key={column} ref={current ? currentCell : undefined}
              className={highlighted.has(`${row}:${column}`)
                ? `preview-search-match${current ? " preview-search-current" : ""}` : undefined}
              aria-current={current ? "true" : undefined}>{String(value)}</td>;
          })}</tr>;
        })}</tbody></table>
      </div>}
    <details className="preview-metadata"><summary>{t("preview.chunkMetadata")}</summary>
      <dl className="preview-context">
        <div><dt>{t("preview.metaChunk")}</dt><dd>{chunk.sequence_id}</dd></div>
        <div><dt>{t("preview.metaShapeDtype")}</dt><dd>{chunk.original_shape.join(" × ")} / {chunk.dtype}</dd></div>
        <div><dt>{t("preview.metaCaptureTime")}</dt><dd>{chunk.timestamp_ns}</dd></div>
        <div><dt>{t("preview.metaSourceConnection")}</dt><dd>{chunk.source_id} / {chunk.connection_id}</dd></div>
        <div><dt>{t("preview.metaGeneration")}</dt><dd>{chunk.generation}</dd></div>
        <div><dt>{t("preview.metaAcqRevision")}</dt><dd>{chunk.acquisition_revision ?? t("preview.unknown")}</dd></div>
        <div><dt>{t("preview.metaEngineRevision")}</dt><dd>{chunk.engine_revision ?? t("preview.unknown")}</dd></div>
        <div><dt>{t("preview.metaProvenance")}</dt><dd>{descriptor?.provenance ?? t("preview.unavailable")}</dd></div>
        <div><dt>{t("preview.metaSampleRate")}</dt><dd>{descriptor ? `${descriptor.sample_rate} Hz` : t("preview.unknown")}</dd></div>
      </dl>
    </details>
  </div>;
}

type DetailState = { chunk: AcquisitionPreviewChunk | null; error: LocalizablePreviewError | null };
type DetailAction =
  | { type: "loading" }
  | { type: "loaded"; chunk: AcquisitionPreviewChunk }
  | { type: "failed"; error: LocalizablePreviewError };

const INITIAL_DETAIL_STATE: DetailState = { chunk: null, error: null };

function detailReducer(_state: DetailState, action: DetailAction): DetailState {
  switch (action.type) {
    case "loading":
      return INITIAL_DETAIL_STATE;
    case "loaded":
      return { chunk: action.chunk, error: null };
    case "failed":
      return { chunk: null, error: action.error };
  }
}

export function PreviewChunkDetail({ generation, captureId, sequenceId, snapshot, selectionKey = 0, onSelectSequence, readChunk = api.acqPreviewChunk }: {
  generation: string;
  captureId: string;
  sequenceId: number;
  snapshot?: Preview;
  selectionKey?: number;
  onSelectSequence?: (sequence: number) => void;
  readChunk?: typeof api.acqPreviewChunk;
}) {
  const { t } = useI18n();
  const [{ chunk, error }, dispatch] = useReducer(detailReducer, INITIAL_DETAIL_STATE);
  useEffect(() => {
    if (chunk?.generation === generation && chunk.capture_id === captureId && chunk.sequence_id === sequenceId) return;
    let alive = true;
    dispatch({ type: "loading" });
    readChunk(generation, captureId, sequenceId).then((value) => {
      if (!alive) return;
      if (!value || value.generation !== generation || value.capture_id !== captureId || value.sequence_id !== sequenceId) {
        dispatch({ type: "failed", error: { kind: "key", key: "preview.error.chunkUnavailable" } });
      } else {
        dispatch({ type: "loaded", chunk: value });
      }
    }).catch((cause: unknown) => {
      if (!alive) return;
      if (cause instanceof ApiError && cause.status === 404) {
        dispatch({ type: "failed", error: { kind: "key", key: "preview.error.chunkUnavailable" } });
      } else {
        dispatch({ type: "failed", error: { kind: "message", message: errorMessage(cause) } });
      }
    });
    return () => { alive = false; };
  }, [generation, captureId, sequenceId, selectionKey, readChunk]);
  if (error) {
    return <p className="error" role="alert">{renderPreviewError(error, t)}</p>;
  }
  return chunk && chunk.generation === generation && chunk.capture_id === captureId && chunk.sequence_id === sequenceId
    ? <PreviewChunkTable key={selectionKey} chunk={chunk} snapshot={snapshot} readChunk={readChunk} onSelectChunk={(value) => {
      dispatch({ type: "loaded", chunk: value });
      onSelectSequence?.(value.sequence_id);
    }} /> : <p role="status">{t("preview.loadingChunk")}</p>;
}

type ChunksState = {
  sequence: number | null;
  selectionKey: number;
  wasRetained: boolean;
  query: string;
  error: LocalizablePreviewError | null;
};

type ChunksAction =
  | { type: "setQuery"; query: string }
  | { type: "select"; sequence: number; inWindow: boolean }
  | { type: "selectError"; error: LocalizablePreviewError }
  | { type: "navigate"; sequence: number }
  | { type: "markRetained" };

const INITIAL_CHUNKS_STATE: ChunksState = {
  sequence: null,
  selectionKey: 0,
  wasRetained: false,
  query: "",
  error: null,
};

function chunksReducer(state: ChunksState, action: ChunksAction): ChunksState {
  switch (action.type) {
    case "setQuery":
      return { ...state, query: action.query };
    case "select":
      return {
        ...state,
        sequence: action.sequence,
        selectionKey: state.selectionKey + 1,
        wasRetained: (action.sequence === state.sequence && state.wasRetained) || action.inWindow,
        error: null,
      };
    case "selectError":
      return { ...state, error: action.error };
    case "navigate":
      return { ...state, sequence: action.sequence, wasRetained: true, error: null };
    case "markRetained":
      return state.wasRetained ? state : { ...state, wasRetained: true };
  }
}

export function PreviewChunks({ snapshot, readChunk }: { snapshot: Preview; readChunk?: typeof api.acqPreviewChunk }) {
  const { t } = useI18n();
  const [{ sequence, selectionKey, wasRetained, query, error }, dispatch] = useReducer(chunksReducer, INITIAL_CHUNKS_STATE);
  const retained = snapshot.chunks.some((chunk) => chunk.sequence_id === sequence);
  useEffect(() => { if (retained) dispatch({ type: "markRetained" }); }, [retained]);
  const select = (value: string) => {
    try {
      const selected = parsePreviewInteger(value, "preview.field.chunkSequence");
      dispatch({
        type: "select",
        sequence: selected,
        inWindow: snapshot.chunks.some((chunk) => chunk.sequence_id === selected),
      });
    } catch (cause) {
      dispatch({ type: "selectError", error: toPreviewError(cause) });
    }
  };
  return <>
    {snapshot.chunks.length > 0 && <p className="meta">
      {t("preview.retainedSummary", {
        count: snapshot.chunks.length,
        first: snapshot.chunks[0].sequence_id,
        last: snapshot.chunks[snapshot.chunks.length - 1].sequence_id,
      })}
    </p>}
    <div className="preview-chunks" role="group" aria-label={t("preview.retainedChunksLabel")}>
      {snapshot.chunks.map((chunk) => {
        const label = t("preview.chunkDotLabel", { id: chunk.sequence_id, samples: chunk.sample_count });
        return <button key={chunk.sequence_id} type="button" className="preview-chunk-dot"
          title={label} aria-label={label} aria-pressed={chunk.sequence_id === sequence}
          onClick={() => select(String(chunk.sequence_id))}>
          <span className="preview-chunk-dot-marker" aria-hidden="true" />
        </button>;
      })}
    </div>
    {!snapshot.chunks.length && <p role="status">{t("preview.noChunksRetained")}</p>}
    <p className="meta">{sequence === null
      ? t("preview.selectChunkPrompt")
      : t("preview.selectedChunkFixed", { id: sequence })}</p>
    <form className="actions" onSubmit={(event) => { event.preventDefault(); select(query); }}>
      <label>{t("preview.field.chunkSequence")} <input value={query} inputMode="numeric"
        onChange={(event) => dispatch({ type: "setQuery", query: event.target.value })} /></label>
      <button type="submit" disabled={!snapshot.capture_id}>{t("preview.viewChunk")}</button>
    </form>
    {error && <p className="error" role="alert">{renderPreviewError(error, t)}</p>}
    {wasRetained && !retained && <p role="status">{t("preview.chunkLeftWindow", { id: sequence ?? 0 })}</p>}
    {sequence !== null && snapshot.capture_id && <PreviewChunkDetail
      generation={snapshot.generation} captureId={snapshot.capture_id} sequenceId={sequence} snapshot={snapshot} readChunk={readChunk}
      selectionKey={selectionKey} onSelectSequence={(value) => dispatch({ type: "navigate", sequence: value })} />}
  </>;
}

const PREVIEW_STATUS_KEYS: Record<string, TranslationKey> = {
  idle: "preview.status.idle",
  capturing: "preview.status.capturing",
  finished: "preview.status.finished",
  error: "preview.status.error",
};

const PREVIEW_REASON_KEYS: Record<string, TranslationKey> = {
  timeout: "preview.reason.timeout",
  unsupported_dtype: "preview.reason.unsupported_dtype",
  invalid_selection: "preview.reason.invalid_selection",
  byte_limit: "preview.reason.byte_limit",
  preview_error: "preview.reason.preview_error",
  chunk_limit: "preview.reason.chunk_limit",
  engine_stopped: "preview.reason.engine_stopped",
  disconnected: "preview.reason.disconnected",
  source_stopped: "preview.reason.source_stopped",
  source_error: "preview.reason.source_error",
  source_eof: "preview.reason.source_eof",
};

export function PreviewStatus({ generation, streaming, onSnapshot, onPreview, readChunk }: PreviewReaders & {
  generation: string;
  streaming: boolean;
  onSnapshot: (snapshot: Preview | null) => void;
}) {
  const { t } = useI18n();
  const status = usePreviewPoll(generation, streaming, 250, onPreview);
  useEffect(() => { onSnapshot(status.error ? null : status.data); }, [status.data, status.error, onSnapshot]);
  const snapshot = status.data;
  const statusErrorMessage = status.error
    ? (status.error instanceof PreviewStatusUnavailableError
      ? t("preview.error.statusUnavailable")
      : status.error.message)
    : null;
  if (!snapshot) {
    return statusErrorMessage ? <p className="error" role="alert">{statusErrorMessage}</p>
      : <p role="status">{t("preview.loadingStatus")}</p>;
  }
  const statusLabel = Object.prototype.hasOwnProperty.call(PREVIEW_STATUS_KEYS, snapshot.status)
    ? t(PREVIEW_STATUS_KEYS[snapshot.status])
    : snapshot.status;
  const reasonLabel = snapshot.reason
    ? (Object.prototype.hasOwnProperty.call(PREVIEW_REASON_KEYS, snapshot.reason)
      ? t(PREVIEW_REASON_KEYS[snapshot.reason])
      : snapshot.reason.replace(/_/g, " "))
    : "";
  return <>
    {statusErrorMessage && <p className="error" role="alert">{t("preview.liveUpdatesPaused", { error: statusErrorMessage })}</p>}
    <p role="status">
      {t("preview.statusCounts", {
        status: statusLabel,
        reason: reasonLabel ? ` · ${reasonLabel}` : "",
        observed: snapshot.observed,
        enqueued: snapshot.enqueued,
        received: snapshot.received,
        dropped: snapshot.dropped,
      })}
    </p>
    <p className="meta">
      {t("preview.currentStream", { chunks: snapshot.stream_chunk_count, samples: snapshot.stream_sample_count })}
      {snapshot.last_sequence >= 0
        ? t("preview.lastSequence", { sequence: snapshot.last_sequence })
        : t("preview.noChunksObserved")}
    </p>
    {!snapshot.available && <p className="error" role="alert">{t("preview.deliveryUnavailable")}</p>}
    {(snapshot.dropped > 0 || snapshot.cache_errors > 0) && <p role="status">
      {t("preview.capturePartial", { oversized: snapshot.oversized, errors: snapshot.cache_errors })}
    </p>}
    {!snapshot.continuous && snapshot.status === "finished" && snapshot.received < snapshot.enqueued
      && <p role="status">{t("preview.sentNotCached")}</p>}
    <PreviewChunks key={snapshot.capture_id ?? "idle"} snapshot={snapshot} readChunk={readChunk} />
  </>;
}

type CapturePanelState = {
  form: PreviewForm;
  snapshot: Preview | null;
  epoch: number;
  busy: boolean;
  error: LocalizablePreviewError | null;
};

type CapturePanelAction =
  | { type: "setField"; name: keyof PreviewForm; value: string | boolean }
  | { type: "syncForm"; form: PreviewForm }
  | { type: "setSnapshot"; snapshot: Preview | null }
  | { type: "applyStart" }
  | { type: "applySuccess"; snapshot: Preview }
  | { type: "applyError"; error: LocalizablePreviewError };

const INITIAL_CAPTURE_PANEL_STATE: CapturePanelState = {
  form: { rows: "0", sampleStart: "0", sampleCount: "128", chunkCount: "32", includeTrigger: true },
  snapshot: null,
  epoch: 0,
  busy: false,
  error: null,
};

function capturePanelReducer(state: CapturePanelState, action: CapturePanelAction): CapturePanelState {
  switch (action.type) {
    case "setField":
      return { ...state, form: { ...state.form, [action.name]: action.value } };
    case "syncForm":
      return { ...state, form: action.form };
    case "setSnapshot":
      return state.snapshot === action.snapshot ? state : { ...state, snapshot: action.snapshot };
    case "applyStart":
      return { ...state, busy: true, error: null };
    case "applySuccess":
      return { ...state, snapshot: action.snapshot, epoch: state.epoch + 1, busy: false, error: null };
    case "applyError":
      return { ...state, busy: false, error: action.error };
  }
}

function CapturePanel({ generation, revision, connectionId, streaming, disabled, onPreview, readChunk }: Context) {
  const { t } = useI18n();
  const [{ form, snapshot, epoch, busy, error }, dispatch] = useReducer(capturePanelReducer, INITIAL_CAPTURE_PANEL_STATE);
  const handleSnapshot = useCallback((next: Preview | null) => {
    dispatch({ type: "setSnapshot", snapshot: next });
  }, []);
  const change = (name: keyof PreviewForm, value: string | boolean) => dispatch({ type: "setField", name, value });
  const applySelection = async () => {
    if (!snapshot) return;
    dispatch({ type: "applyStart" });
    try {
      const result = await api.acqPreviewStart({
        generation,
        expected_revision: revision,
        connection_id: connectionId!,
        selection: parsePreviewSelection({ ...form, chunkCount: String(snapshot.limits.max_chunks) }, snapshot.limits),
        continuous: true,
      });
      if (!result) {
        dispatch({ type: "applyError", error: { kind: "key", key: "preview.error.noStatusReturned" } });
        return;
      }
      dispatch({ type: "applySuccess", snapshot: result });
    } catch (cause) {
      dispatch({ type: "applyError", error: toPreviewError(cause) });
    }
  };
  return <>
    <p className="meta">
      {t("preview.windowHelp", {
        limit: snapshot ? t("preview.windowLimit", { max: snapshot.limits.max_chunks }) : "",
      })}
    </p>
    <details onToggle={(event) => {
      const selected = snapshot?.selection;
      if (event.currentTarget.open && selected) {
        dispatch({
          type: "syncForm",
          form: {
            rows: (selected.rows ?? [0]).join(", "),
            sampleStart: String(selected.sample_start ?? 0),
            sampleCount: String(selected.sample_count ?? 128),
            chunkCount: String(snapshot!.limits.max_chunks),
            includeTrigger: selected.include_trigger ?? true,
          },
        });
      }
    }}>
      <summary>{t("preview.matrixSelection")}</summary>
      <p className="meta">{t("preview.matrixSelectionHelp")}</p>
      <fieldset disabled={busy || disabled} className="preview-selection">
        <legend>{t("preview.rowsAndSamplesLegend")}</legend>
        <label>{t("preview.signalRowsLabel")}<input value={form.rows} onChange={(event) => change("rows", event.target.value)} /></label>
        <label>{t("preview.field.sampleStart")}<input inputMode="numeric" value={form.sampleStart} onChange={(event) => change("sampleStart", event.target.value)} /></label>
        <label>{t("preview.samplesPerChunkLabel")}<input inputMode="numeric" value={form.sampleCount} onChange={(event) => change("sampleCount", event.target.value)} /></label>
        <label className="preview-trigger"><input type="checkbox" checked={form.includeTrigger} onChange={(event) => change("includeTrigger", event.target.checked)} />{t("preview.includeTriggerLabel")}</label>
      </fieldset>
      {snapshot && <p className="meta">
        {t("preview.limitsSummary", {
          rows: snapshot.limits.max_rows,
          samples: snapshot.limits.max_samples,
          values: snapshot.limits.max_values,
        })}
      </p>}
      <button type="button" disabled={busy || disabled || !streaming || !connectionId || !snapshot?.available}
        onClick={() => void applySelection()}>{t("preview.applySelection")}</button>
    </details>
    {!streaming && <p className="meta">{t("preview.startReadingHint")}</p>}
    {error && <p className="error" role="alert">{renderPreviewError(error, t)}</p>}
    <PreviewStatus key={epoch} generation={generation} streaming={streaming} onSnapshot={handleSnapshot} onPreview={onPreview} readChunk={readChunk} />
  </>;
}

export function AcquisitionPreview({ generation, revision, connectionId, streaming, disabled, onPreview, readChunk, onOpenChange }: PreviewReaders & {
  generation: string | null | undefined;
  revision: string | null | undefined;
  connectionId: string | null;
  streaming: boolean;
  disabled: boolean;
  onOpenChange?: (open: boolean) => void;
}) {
  const { t } = useI18n();
  const [open, setOpen] = useState(false);
  return <details className="acquisition-preview" open={open} onToggle={(event) => {
    setOpen(event.currentTarget.open);
    onOpenChange?.(event.currentTarget.open);
  }}>
    <summary>{t("preview.inspectChunks")}</summary>
    {open && (generation && revision ? <CapturePanel key={`${generation}:${connectionId}:${revision}`}
      generation={generation} revision={revision} connectionId={connectionId} streaming={streaming}
      disabled={disabled} onPreview={onPreview} readChunk={readChunk} />
      : <p className="meta">{t("preview.startEngineHint")}</p>)}
  </details>;
}
