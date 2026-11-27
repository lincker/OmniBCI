/** Re-export pure trial control utilities for compatibility with existing callers. */
export {
  MAX_TRIALS,
  buildTrialBatch,
  deriveSequenceSummary,
  parseTrialSequence,
  readTrialControls,
  type TrialBatchResult,
  type TrialControl,
  type TrialValidationError,
} from "./domain/trial-plan";
