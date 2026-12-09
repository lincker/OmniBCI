"""Bind decoded target IDs to effector actions without device-specific code."""
from collections.abc import Sequence
from dataclasses import dataclass
import re

from omnibci.domain.classification import MAX_SAFE_TARGET_ID
from omnibci.domain.signal_info import integer, name, record, sequence

_ACTION_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


def _target_id(value: object) -> None:
    integer(value, "target_id")
    if value > MAX_SAFE_TARGET_ID:
        raise ValueError(f"target_id must be <= {MAX_SAFE_TARGET_ID}")


def _optional_text(value: object, field: str) -> None:
    if value is not None:
        name(value, field)


def _identifier(value: object, field: str) -> None:
    if not isinstance(value, str) or not _ACTION_ID_RE.fullmatch(value):
        raise ValueError(f"{field} must match ^[a-z0-9][a-z0-9_-]{{0,63}}$")


@dataclass(frozen=True, slots=True)
class DecoderTarget:
    """A target ID a decoder can emit, declared read-only in its manifest."""
    target_id: int
    label: str

    def __post_init__(self) -> None:
        _target_id(self.target_id)
        name(self.label, "target label")

    def to_dict(self) -> dict:
        return {"target_id": self.target_id, "label": self.label}

    @classmethod
    def from_dict(cls, value: dict) -> "DecoderTarget":
        return cls(**record(value, "decoder target", set(cls.__dataclass_fields__)))


@dataclass(frozen=True, slots=True)
class EffectorAction:
    """A device function an effector can execute, declared read-only in its manifest."""
    action_id: str
    label: str
    description: str | None = None

    def __post_init__(self) -> None:
        _identifier(self.action_id, "action_id")
        name(self.label, "action label")
        _optional_text(self.description, "action description")

    def to_dict(self) -> dict:
        result = {"action_id": self.action_id, "label": self.label}
        if self.description is not None:
            result["description"] = self.description
        return result

    @classmethod
    def from_dict(cls, value: dict) -> "EffectorAction":
        return cls(**record(value, "effector action", set(cls.__dataclass_fields__)))


def unique_declarations(values: Sequence, key: str, field: str) -> tuple:
    """Reject duplicate manifest declarations by their identifier."""
    items = sequence(values, field)
    if len({getattr(item, key) for item in items}) != len(items):
        raise ValueError(f"{field} must have unique {key} values")
    return items


@dataclass(frozen=True, slots=True)
class TargetBinding:
    target_id: int
    action_id: str

    def __post_init__(self) -> None:
        _target_id(self.target_id)
        _identifier(self.action_id, "action_id")

    def to_dict(self) -> dict:
        return {"target_id": self.target_id, "action_id": self.action_id}

    @classmethod
    def from_dict(cls, value: dict) -> "TargetBinding":
        data = record(value, "target binding", set(cls.__dataclass_fields__))
        if set(data) != set(cls.__dataclass_fields__):
            raise ValueError("target binding requires target_id and action_id")
        return cls(**data)


@dataclass(frozen=True, slots=True)
class TargetMapping:
    """Each target maps to at most one action; several targets may share an action."""
    schema_version: int = 1
    bindings: tuple[TargetBinding, ...] = ()

    def __post_init__(self) -> None:
        if type(self.schema_version) is not int or self.schema_version != 1:
            raise ValueError("Unsupported target mapping schema_version")
        bindings = sequence(self.bindings, "bindings")
        if any(not isinstance(binding, TargetBinding) for binding in bindings):
            raise ValueError("bindings must contain TargetBinding records")
        if len({binding.target_id for binding in bindings}) != len(bindings):
            raise ValueError("A target can be bound to only one action")
        ordered = tuple(sorted(bindings, key=lambda binding: binding.target_id))
        object.__setattr__(self, "bindings", ordered)

    def action_for(self, target_id: int) -> str | None:
        return next((binding.action_id for binding in self.bindings if binding.target_id == target_id), None)

    def validate_actions(self, actions: Sequence[EffectorAction]) -> None:
        declared = {action.action_id for action in actions}
        unknown = sorted({binding.action_id for binding in self.bindings} - declared)
        if unknown:
            raise ValueError(f"Effector does not declare actions: {', '.join(unknown)}")

    def to_dict(self) -> dict:
        return {"schema_version": self.schema_version, "bindings": [binding.to_dict() for binding in self.bindings]}

    @classmethod
    def from_dict(cls, value: dict) -> "TargetMapping":
        data = record(value, "target mapping", set(cls.__dataclass_fields__))
        data["bindings"] = tuple(TargetBinding.from_dict(item) for item in sequence(data.get("bindings", ()), "bindings"))
        return cls(**data)
