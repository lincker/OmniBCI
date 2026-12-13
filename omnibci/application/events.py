"""Pickle-safe EventBus payload contracts owned by the application layer."""
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from enum import Enum
import json
import re
from typing import Any, Literal, Mapping

from omnibci.application.plugin_management.identity import valid_engine_revision
from omnibci.application.source_checkpoint import checkpoint_from_receipt
from omnibci.domain.classification import Classification
from omnibci.domain.ports.acquisition import SourceCheckpoint


def _require_nonempty_text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(f"Invalid {label}")
    return value


def _require_int(value: Any, label: str, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"Invalid {label}")
    return value


@dataclass(frozen=True)
class TrialOutcome:
    """One decoded result, numbered within an engine generation."""
    generation: str
    trial_number: int
    classification: Classification
    processing_revision: str | None = None
    acquisition_revision: str | None = None

    def to_dict(self) -> dict:
        """Project the common result fields without choosing a transport envelope."""
        result = {"generation": self.generation, "trial_number": self.trial_number,
                  "target_id": self.classification.target_id, "event_id": self.classification.event_id,
                  "confidence": self.classification.confidence, "forced": self.classification.forced,
                  "produced_at": self.classification.produced_at.isoformat()}
        if self.processing_revision is not None:
            result["processing_revision"] = self.processing_revision
        if self.acquisition_revision is not None:
            result["acquisition_revision"] = self.acquisition_revision
        return result


@dataclass(frozen=True)
class EpochProcessed:
    """One terminal epoch record for local inspection, separate from output commands."""

    generation: str
    epoch_number: int
    event_id: int | None
    processing_revision: str | None
    sample_rate: float | None
    channel_count: int
    sample_count: int
    pre_trigger_samples: int
    started_at: datetime
    completed_at: datetime
    status: str
    reason: str
    classification: Classification | None = None
    trial_number: int | None = None
    error: str | None = None
    acquisition_revision: str | None = None
    detail: str | None = None


@dataclass(frozen=True)
class AcquisitionSnapshot:
    """Authoritative device state emitted by the acquisition worker."""
    connected: bool
    streaming: bool
    connection_id: str | None = None


@dataclass(frozen=True)
class StreamBarrier:
    """Ordered completion marker after acquisition stops downstream delivery."""

    command_id: str | None
    generation: str | None
    acquisition_revision: str | None
    last_sequence: int
    engine_revision: str | None = None
    command: str = "StopAndDrain"
    input_id: str | None = None


@dataclass(frozen=True)
class SignalPreparationReceipt:
    """One source connection and processing plan prepared for one input."""

    generation: str
    acquisition_revision: str
    processing_revision: str
    engine_revision: str
    connection_id: str
    source_fingerprint: str
    plan_fingerprint: str
    input_id: str

    def __post_init__(self):
        for field in fields(self):
            value = getattr(self, field.name)
            if not isinstance(value, str) or not value.strip() or value != value.strip():
                raise ValueError(f"Invalid signal preparation {field.name}")
        for name in ("source_fingerprint", "plan_fingerprint"):
            if re.fullmatch(r"[0-9a-f]{64}", getattr(self, name)) is None:
                raise ValueError(f"Invalid signal preparation {name}")

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_value(cls, value) -> "SignalPreparationReceipt":
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping) or set(value) != {field.name for field in fields(cls)}:
            raise ValueError("Missing or invalid signal preparation receipt")
        return cls(**value)


@dataclass(frozen=True)
class ProcessingInputStart:
    """First message of one prepared input attachment, before its samples."""

    command_id: str
    receipt: SignalPreparationReceipt
    last_sequence: int

    def __post_init__(self):
        if not isinstance(self.receipt, SignalPreparationReceipt):
            raise ValueError("Input boundary requires a signal preparation receipt")


@dataclass(frozen=True)
class StreamDrainReceipt:
    """Signal Processing completion evidence; physical outputs are not acknowledged."""

    generation: str | None
    acquisition_revision: str | None
    last_sequence: int
    completed_trials: int
    interrupted_epoch: bool
    outputs_settled: bool = False
    processing_revision: str | None = None
    engine_revision: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_value(cls, value) -> "StreamDrainReceipt":
        if not isinstance(value, Mapping) or set(value) != {
            "generation", "acquisition_revision", "last_sequence",
            "completed_trials", "interrupted_epoch", "outputs_settled",
            "processing_revision", "engine_revision",
        }:
            raise ValueError("Missing or invalid stream drain receipt")
        for field in ("generation", "acquisition_revision", "processing_revision", "engine_revision"):
            if value[field] is not None and (
                not isinstance(value[field], str) or not value[field]
            ):
                raise ValueError(f"Invalid drain receipt {field}")
        if type(value["last_sequence"]) is not int or value["last_sequence"] < -1:
            raise ValueError("Invalid drain receipt sequence")
        if type(value["completed_trials"]) is not int or value["completed_trials"] < 0:
            raise ValueError("Invalid drain receipt trial count")
        if type(value["interrupted_epoch"]) is not bool or value["outputs_settled"] is not False:
            raise ValueError("Invalid drain receipt completion flags")
        return cls(**value)


@dataclass(frozen=True, slots=True)
class ProcessingAttachmentReceipt:
    """Signal Processing confirmation that a prepared input boundary is attached."""

    generation: str
    acquisition_revision: str
    processing_revision: str
    engine_revision: str
    connection_id: str
    source_fingerprint: str
    plan_fingerprint: str
    input_id: str
    attached: bool = True
    last_sequence: int = -1

    def __post_init__(self) -> None:
        SignalPreparationReceipt(
            generation=self.generation,
            acquisition_revision=self.acquisition_revision,
            processing_revision=self.processing_revision,
            engine_revision=self.engine_revision,
            connection_id=self.connection_id,
            source_fingerprint=self.source_fingerprint,
            plan_fingerprint=self.plan_fingerprint,
            input_id=self.input_id,
        )
        _require_int(self.last_sequence, "attachment last_sequence", -1)
        if self.attached is not True:
            raise ValueError("Processing did not confirm input attachment")

    def matches_preparation(self, receipt: SignalPreparationReceipt) -> bool:
        return (
            self.generation == receipt.generation
            and self.acquisition_revision == receipt.acquisition_revision
            and self.processing_revision == receipt.processing_revision
            and self.engine_revision == receipt.engine_revision
            and self.connection_id == receipt.connection_id
            and self.source_fingerprint == receipt.source_fingerprint
            and self.plan_fingerprint == receipt.plan_fingerprint
            and self.input_id == receipt.input_id
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_value(cls, value: Any) -> "ProcessingAttachmentReceipt":
        if isinstance(value, cls):
            return value
        expected = {item.name for item in fields(cls)}
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError("Missing or invalid processing attachment receipt")
        return cls(**value)


@dataclass(frozen=True, slots=True)
class ProcessingResetReceipt:
    """Signal Processing confirmation that an attached input boundary was reset."""

    generation: str
    engine_revision: str
    processing_revision: str
    attached: bool = False

    def __post_init__(self) -> None:
        for attr in ("generation", "engine_revision", "processing_revision"):
            _require_nonempty_text(getattr(self, attr), f"processing reset {attr}")
        if self.attached is not False:
            raise ValueError("Processing did not confirm input reset")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_value(cls, value: Any) -> "ProcessingResetReceipt":
        if isinstance(value, cls):
            return value
        expected = {item.name for item in fields(cls)}
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError("Missing or invalid processing reset receipt")
        return cls(**value)


@dataclass(frozen=True, slots=True)
class ProcessingConfigurationReceipt:
    """Signal Processing hot-swap stage or cancel confirmation receipt."""

    status: Literal["applied", "cancelled"]
    command_id: str
    applied_revision: str
    generation: str
    engine_revision: str

    def __post_init__(self) -> None:
        for attr in ("command_id", "applied_revision", "generation", "engine_revision"):
            _require_nonempty_text(getattr(self, attr), f"processing configuration {attr}")
        if self.status not in ("applied", "cancelled"):
            raise ValueError("Invalid processing configuration outcome")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_value(cls, value: Any) -> "ProcessingConfigurationReceipt":
        if isinstance(value, cls):
            return value
        expected = {item.name for item in fields(cls)}
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError("Missing or invalid processing configuration receipt")
        return cls(**value)


@dataclass(frozen=True, slots=True, init=False)
class SourceCheckpointReceipt:
    """Acquisition resume capability and optional checkpoint receipt."""

    generation: str
    engine_revision: str
    acquisition_revision: str
    resume_mode: Literal["checkpoint", "live-current", "restart-only"]
    _checkpoint_resource_id: str | None = field(repr=False)
    _checkpoint_resource_revision: str | None = field(repr=False)
    _checkpoint_state_json: str | None = field(repr=False)

    def __init__(
        self,
        generation: str,
        engine_revision: str,
        acquisition_revision: str,
        resume_mode: Literal["checkpoint", "live-current", "restart-only"],
        checkpoint: SourceCheckpoint | None = None,
    ) -> None:
        _require_nonempty_text(generation, "source checkpoint generation")
        _require_nonempty_text(engine_revision, "source checkpoint engine_revision")
        _require_nonempty_text(acquisition_revision, "source checkpoint acquisition_revision")
        if resume_mode not in ("restart-only", "live-current", "checkpoint"):
            raise ValueError("Source did not acknowledge a valid resume_mode")
        if resume_mode == "checkpoint":
            if not isinstance(checkpoint, SourceCheckpoint):
                raise ValueError("Source did not provide a resumable checkpoint")
            validated = checkpoint_from_receipt({
                "resume_mode": resume_mode,
                "checkpoint": {
                    "resource_id": checkpoint.resource_id,
                    "resource_revision": checkpoint.resource_revision,
                    "state": checkpoint.state,
                },
            })
            if validated is None:
                raise ValueError("Source did not provide a resumable checkpoint")
            resource_id: str | None = validated.resource_id
            resource_revision: str | None = validated.resource_revision
            state_json: str | None = json.dumps(
                validated.state, sort_keys=True, separators=(",", ":"), allow_nan=False,
            )
        else:
            if checkpoint is not None:
                raise ValueError("Non-checkpoint source must return None")
            resource_id = None
            resource_revision = None
            state_json = None
        object.__setattr__(self, "generation", generation)
        object.__setattr__(self, "engine_revision", engine_revision)
        object.__setattr__(self, "acquisition_revision", acquisition_revision)
        object.__setattr__(self, "resume_mode", resume_mode)
        object.__setattr__(self, "_checkpoint_resource_id", resource_id)
        object.__setattr__(self, "_checkpoint_resource_revision", resource_revision)
        object.__setattr__(self, "_checkpoint_state_json", state_json)

    @property
    def checkpoint(self) -> SourceCheckpoint | None:
        if self._checkpoint_state_json is None:
            return None
        if self._checkpoint_resource_id is None or self._checkpoint_resource_revision is None:
            raise ValueError("Incomplete checkpoint identity")
        return SourceCheckpoint(
            resource_id=self._checkpoint_resource_id,
            resource_revision=self._checkpoint_resource_revision,
            state=json.loads(self._checkpoint_state_json),
        )

    def __copy__(self) -> "SourceCheckpointReceipt":
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> "SourceCheckpointReceipt":
        return self

    def to_dict(self) -> dict[str, Any]:
        return {
            "generation": self.generation,
            "engine_revision": self.engine_revision,
            "acquisition_revision": self.acquisition_revision,
            "resume_mode": self.resume_mode,
            "checkpoint": None if self._checkpoint_state_json is None else {
                "resource_id": self._checkpoint_resource_id,
                "resource_revision": self._checkpoint_resource_revision,
                "state": json.loads(self._checkpoint_state_json),
            },
        }

    @classmethod
    def from_value(cls, value: Any) -> "SourceCheckpointReceipt":
        if isinstance(value, cls):
            return value
        expected = {"generation", "engine_revision", "acquisition_revision", "resume_mode", "checkpoint"}
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError("Missing or invalid source checkpoint receipt")
        checkpoint = checkpoint_from_receipt(value)
        return cls(
            generation=value["generation"],
            engine_revision=value["engine_revision"],
            acquisition_revision=value["acquisition_revision"],
            resume_mode=value["resume_mode"],
            checkpoint=checkpoint,
        )


@dataclass(frozen=True, slots=True)
class SourceRestoreReceipt:
    """Acquisition confirmation that a source checkpoint was restored."""

    generation: str
    engine_revision: str
    acquisition_revision: str
    restored: bool = True

    def __post_init__(self) -> None:
        for attr in ("generation", "engine_revision", "acquisition_revision"):
            _require_nonempty_text(getattr(self, attr), f"source restore {attr}")
        if self.restored is not True:
            raise ValueError("Source did not confirm checkpoint restoration")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_value(cls, value: Any) -> "SourceRestoreReceipt":
        if isinstance(value, cls):
            return value
        expected = {item.name for item in fields(cls)}
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError("Missing or invalid source restore receipt")
        return cls(**value)


@dataclass(frozen=True, slots=True)
class StimulationPauseReceipt:
    """Stimulation confirmation that rendering paused and pending trials cancelled."""

    generation: str
    module_revision: str
    engine_revision: str | None
    paused: bool = True
    renderer_stopped: bool = True
    cancelled_trials: int = 0

    def __post_init__(self) -> None:
        _require_nonempty_text(self.generation, "stimulation pause generation")
        _require_nonempty_text(self.module_revision, "stimulation pause module_revision")
        if not valid_engine_revision("stimulation", self.engine_revision):
            raise ValueError("Invalid output Engine revision")
        if self.paused is not True:
            raise ValueError("Output did not confirm paused")
        if self.renderer_stopped is not True:
            raise ValueError("Output did not confirm renderer_stopped")
        _require_int(self.cancelled_trials, "stimulation cancelled_trials")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_value(cls, value: Any) -> "StimulationPauseReceipt":
        if isinstance(value, cls):
            return value
        expected = {item.name for item in fields(cls)}
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError("Missing or invalid stimulation pause receipt")
        return cls(**value)


@dataclass(frozen=True, slots=True)
class ActuationSettleReceipt:
    """Actuation confirmation that outputs settled and pending commands cancelled."""

    generation: str
    module_revision: str
    engine_revision: str | None
    paused: bool = True
    execution_complete: bool = True
    outputs_settled: bool = True
    pending_cancelled: int = 0

    def __post_init__(self) -> None:
        _require_nonempty_text(self.generation, "actuation settle generation")
        _require_nonempty_text(self.module_revision, "actuation settle module_revision")
        if not valid_engine_revision("actuation", self.engine_revision):
            raise ValueError("Invalid output Engine revision")
        if self.paused is not True:
            raise ValueError("Output did not confirm paused")
        if self.execution_complete is not True:
            raise ValueError("Output did not confirm execution_complete")
        if self.outputs_settled is not True:
            raise ValueError("Output did not confirm outputs_settled")
        _require_int(self.pending_cancelled, "actuation pending_cancelled")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_value(cls, value: Any) -> "ActuationSettleReceipt":
        if isinstance(value, cls):
            return value
        expected = {item.name for item in fields(cls)}
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError("Missing or invalid actuation settle receipt")
        return cls(**value)


@dataclass(frozen=True, slots=True)
class ActuationResumeReceipt:
    """Actuation confirmation that device execution resumed."""

    generation: str
    module_revision: str
    engine_revision: str | None
    resumed: bool = True
    paused: bool = False

    def __post_init__(self) -> None:
        _require_nonempty_text(self.generation, "actuation resume generation")
        _require_nonempty_text(self.module_revision, "actuation resume module_revision")
        if not valid_engine_revision("actuation", self.engine_revision):
            raise ValueError("Invalid output Engine revision")
        if self.resumed is not True:
            raise ValueError("Output did not confirm resumed")
        if self.paused is not False:
            raise ValueError("Output did not confirm paused")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_value(cls, value: Any) -> "ActuationResumeReceipt":
        if isinstance(value, cls):
            return value
        expected = {item.name for item in fields(cls)}
        if not isinstance(value, dict) or set(value) != expected:
            raise ValueError("Missing or invalid actuation resume receipt")
        return cls(**value)


@dataclass(frozen=True)
class CommandRequest:
    """Correlation envelope for a command that requires execution confirmation.

    ``payload`` remains command-specific.  The envelope itself is deliberately
    made only of pickle/JSON-friendly fields so the same contract can cross the
    local multiprocessing queues and the stimulation TCP channel.
    """

    command_id: str
    payload: Any = None

    @classmethod
    def from_value(cls, value: Any) -> "CommandRequest | None":
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            return None
        command_id = value.get("command_id")
        if not isinstance(command_id, str) or not command_id:
            return None
        return cls(command_id=command_id, payload=value.get("payload"))


class CommandFailureKind(str, Enum):
    """Why a command did not complete successfully."""

    REJECTED = "rejected"
    EXECUTION_FAILED = "execution_failed"


@dataclass(frozen=True)
class CommandResult:
    """Terminal execution result returned by a command consumer."""

    command_id: str
    command: str
    ok: bool
    message: str | None = None
    error_code: str | None = None
    failure_kind: CommandFailureKind | None = None
    data: dict[str, Any] | None = None

    @classmethod
    def from_value(cls, value: Any) -> "CommandResult | None":
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            return None
        command_id = value.get("command_id")
        command = value.get("command")
        ok = value.get("ok")
        if (
            not isinstance(command_id, str)
            or not command_id
            or not isinstance(command, str)
            or not command
            or not isinstance(ok, bool)
        ):
            return None
        message = value.get("message")
        error_code = value.get("error_code")
        raw_failure_kind = value.get("failure_kind")
        data = value.get("data")
        if data is not None and not isinstance(data, Mapping):
            return None
        try:
            failure_kind = (
                CommandFailureKind(raw_failure_kind)
                if raw_failure_kind is not None
                else None
            )
        except ValueError:
            return None
        return cls(
            command_id=command_id,
            command=command,
            ok=ok,
            message=message if isinstance(message, str) else None,
            error_code=error_code if isinstance(error_code, str) else None,
            failure_kind=failure_kind,
            data=dict(data) if data is not None else None,
        )
