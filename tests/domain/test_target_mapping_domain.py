"""Domain invariants for decoder targets, effector actions, and target mappings."""
import pytest

from omnibci.domain.classification import Classification, MAX_SAFE_TARGET_ID
from omnibci.domain.ports.algorithm import Prediction
from omnibci.domain.target_mapping import (
    DecoderTarget,
    EffectorAction,
    TargetBinding,
    TargetMapping,
    unique_declarations,
)


def test_decoder_target_round_trip_and_validation():
    target = DecoderTarget(1, "Up")
    assert DecoderTarget.from_dict(target.to_dict()) == target
    for bad in (
        {"target_id": -1, "label": "Up"},
        {"target_id": True, "label": "Up"},
        {"target_id": 1.0, "label": "Up"},
        {"target_id": 1, "label": "   "},
        {"target_id": 1, "label": "Up", "extra": 1},
    ):
        with pytest.raises(ValueError):
            DecoderTarget.from_dict(bad)


def test_effector_action_round_trip_and_validation():
    action = EffectorAction("move_up", "Move up", "Raise the arm")
    assert EffectorAction.from_dict(action.to_dict()) == action
    minimal = EffectorAction("stop", "Stop")
    assert minimal.to_dict() == {"action_id": "stop", "label": "Stop"}
    assert EffectorAction.from_dict(minimal.to_dict()) == minimal
    for bad in (
        {"action_id": "", "label": "Up"},
        {"action_id": " move_up", "label": "Up"},
        {"action_id": "Move_Up", "label": "Up"},
        {"action_id": "_leading", "label": "Up"},
        {"action_id": "-leading", "label": "Up"},
        {"action_id": "a" * 65, "label": "Up"},
        {"action_id": "move_up", "label": ""},
        {"action_id": "move_up", "label": "Up", "description": "  "},
        {"action_id": "move_up", "label": "Up", "extra": True},
    ):
        with pytest.raises(ValueError):
            EffectorAction.from_dict(bad)


def test_unique_declarations_rejects_duplicates():
    with pytest.raises(ValueError, match="target_id"):
        unique_declarations((DecoderTarget(1, "Up"), DecoderTarget(1, "Dup")), "target_id", "targets")
    with pytest.raises(ValueError, match="action_id"):
        unique_declarations((EffectorAction("a", "A"), EffectorAction("a", "B")), "action_id", "actions")


def test_target_mapping_allows_many_to_one_and_rejects_duplicate_targets():
    mapping = TargetMapping(bindings=(
        TargetBinding(1, "move_up"),
        TargetBinding(2, "move_up"),
        TargetBinding(3, "stop"),
    ))
    assert TargetMapping.from_dict(mapping.to_dict()) == mapping
    assert mapping.action_for(1) == "move_up"
    assert mapping.action_for(2) == "move_up"
    assert mapping.action_for(99) is None

    with pytest.raises(ValueError, match="only one action"):
        TargetMapping(bindings=(TargetBinding(1, "move_up"), TargetBinding(1, "stop")))


def test_target_mapping_validates_schema_version_and_declared_actions():
    assert TargetMapping().to_dict() == {"schema_version": 1, "bindings": []}
    for bad in (
        {"schema_version": 2, "bindings": []},
        {"schema_version": True, "bindings": []},
        {"schema_version": 1, "bindings": [{"target_id": 1}]},
        {"schema_version": 1, "bindings": [{"target_id": -1, "action_id": "go"}]},
        {"schema_version": 1, "bindings": [{"target_id": 1, "action_id": " go "}]},
    ):
        with pytest.raises(ValueError):
            TargetMapping.from_dict(bad)

    actions = (EffectorAction("move_up", "Move up"), EffectorAction("stop", "Stop"))
    TargetMapping(bindings=(TargetBinding(1, "move_up"),)).validate_actions(actions)
    with pytest.raises(ValueError, match="fly, jump"):
        TargetMapping(bindings=(
            TargetBinding(1, "jump"),
            TargetBinding(2, "fly"),
        )).validate_actions(actions)


def test_target_id_enforces_safe_integer_bounds():
    for valid in (0, MAX_SAFE_TARGET_ID):
        assert DecoderTarget.from_dict({"target_id": valid, "label": "Ok"}).target_id == valid
        assert TargetBinding.from_dict({"target_id": valid, "action_id": "go"}).target_id == valid
        assert Prediction(valid).target_id == valid
        assert Classification(target_id=valid, event_id=1).target_id == valid

    for overflow in (MAX_SAFE_TARGET_ID + 1, MAX_SAFE_TARGET_ID + 2):
        with pytest.raises(ValueError):
            DecoderTarget(overflow, "Too big")
        with pytest.raises(ValueError):
            TargetBinding(overflow, "go")
        with pytest.raises(ValueError):
            Prediction(overflow)
        with pytest.raises(ValueError):
            Classification(target_id=overflow, event_id=1)


def test_target_mapping_normalizes_binding_order_by_target_id():
    ordered = TargetMapping(bindings=(TargetBinding(1, "move_up"), TargetBinding(2, "stop")))
    reversed_order = TargetMapping(bindings=(TargetBinding(2, "stop"), TargetBinding(1, "move_up")))
    assert ordered == reversed_order
    assert ordered.to_dict() == reversed_order.to_dict() == {
        "schema_version": 1,
        "bindings": [
            {"target_id": 1, "action_id": "move_up"},
            {"target_id": 2, "action_id": "stop"},
        ],
    }
