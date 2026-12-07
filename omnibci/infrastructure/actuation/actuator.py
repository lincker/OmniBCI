"""
Actuator — device lifecycle for the actuation subsystem.

Mirrors the plugin-loading part of stimulation's Stimulator: loads the
Effector plugin pinned by the accepted activation and drives its setup / execute / quiesce / teardown contract.
The binding's target mapping translates decoded target IDs into declared effector actions.
No render loop — the actuator is command-driven.
"""

import logging
from copy import deepcopy
from typing import Mapping, Optional

from omnibci.domain.classification import MAX_SAFE_TARGET_ID, _normalize_confidence
from omnibci.domain.ports.effector import Effector
from omnibci.domain.target_mapping import TargetMapping
from omnibci.infrastructure.plugin_management.loader import PluginLoader

logger = logging.getLogger(__name__)

_SLOT = "actuation.effector"


class Actuator:
    def __init__(
        self,
        *,
        plugin_loader: type[PluginLoader] = PluginLoader,
        settings_snapshot: dict,
    ) -> None:
        self.effector: Optional[Effector] = None
        self._declared_actions: frozenset[str] | None = None
        self._target_mapping: TargetMapping | None = None
        self._plugin_loader = plugin_loader
        self._settings_snapshot = deepcopy(settings_snapshot)

    # ── Manifest-resolved plugin loading ──────────────────────────────────

    def _load_effector(self) -> Optional[Effector]:
        from omnibci.infrastructure.plugin_management.preparation import configured_bindings
        from omnibci.infrastructure.plugin_management.runtime import load_configured_plugin_bundle
        binding = next(iter(configured_bindings(self._settings_snapshot, slot=_SLOT)), None)
        if binding is None or binding.target_mapping is None:
            raise RuntimeError(f"{_SLOT} requires a target_mapping")
        loaded = load_configured_plugin_bundle(
            self._settings_snapshot, _SLOT, "effector", Effector,
            loader=self._plugin_loader,
        )
        binding.target_mapping.validate_actions(loaded.descriptor.actions)
        self._declared_actions = frozenset(action.action_id for action in loaded.descriptor.actions)
        self._target_mapping = binding.target_mapping
        return loaded.instance

    # ── Lifecycle ─────────────────────────────────────────────────────────

    def setup(self) -> None:
        """Load the configured Effector plugin and acquire the device.

        Raises RuntimeError when no effector is configured/loadable — the
        subsystem cannot serve without one (same failure mode as stimulation
        failing to load a paradigm).
        """
        if self.effector is not None:
            raise RuntimeError("Effector still owns resources; teardown before setup")
        effector = self._load_effector()
        if effector is None:
            raise RuntimeError(
                "No Effector plugin loaded (check the accepted activation and the "
                "effectors plugin directory)"
            )
        self.effector = effector
        try:
            if effector.setup() is not None:
                raise TypeError("Effector.setup must return None")
        except BaseException as setup_exc:
            # setup() may fail after opening a serial port, claiming a device,
            # or moving hardware into an intermediate state.  Always give the
            # plugin a best-effort chance to roll that work back, while keeping
            # the original setup exception as the one callers observe.
            try:
                self.teardown()
            except BaseException as teardown_exc:
                raise setup_exc from teardown_exc
            raise
        logger.info("Actuator ready (effector=%s)", type(effector).__name__)

    def device_command(self, parameters: Mapping[str, object]) -> dict | None:
        """Translate host intent parameters into the Effector payload; None when the target is unbound."""
        if self._target_mapping is None:
            raise RuntimeError("Actuator.device_command called before setup()")
        target_id = parameters.get("target_id")
        if type(target_id) is not int or not 0 <= target_id <= MAX_SAFE_TARGET_ID:
            raise ValueError(f"target_id must be an integer between 0 and {MAX_SAFE_TARGET_ID}")
        action = self._target_mapping.action_for(target_id)
        if action is None:
            return None
        confidence = parameters.get("confidence")
        return {"action": action, **({} if confidence is None else {"confidence": confidence})}

    def execute(self, command: Mapping[str, object]) -> None:
        """Carry out one translated Effector payload.

        If this method raises, the application pauses device commands and
        reports COMMAND_FAILED. Commands can resume after SettleActuation
        confirms quiescence and ResumeActuation succeeds.
        """
        if self.effector is None:
            raise RuntimeError("Actuator.execute called before setup()")
        if self._declared_actions is None:
            raise RuntimeError("Effector actions have not been prepared")
        if not isinstance(command, Mapping):
            raise ValueError("Effector command must be a mapping")
        unknown = sorted(set(command) - {"action", "confidence"})
        if unknown:
            raise ValueError(f"Unknown effector command fields: {', '.join(map(str, unknown))}")
        action = command.get("action")
        if not isinstance(action, str) or action not in self._declared_actions:
            raise ValueError(f"Undeclared effector action: {action!r}")
        payload: dict[str, object] = {"action": action}
        if "confidence" in command:
            confidence = _normalize_confidence(command["confidence"])
            if confidence is None:
                raise ValueError("Effector command confidence must be a finite real number in [0, 1]")
            payload["confidence"] = confidence
        if self.effector.execute(payload) is not None:
            raise TypeError("Effector.execute must return None")

    def teardown(self) -> None:
        """Release the device; safe to call when setup never completed."""
        if self.effector is not None:
            if self.effector.teardown() is not None:
                raise TypeError("Effector.teardown must return None")
            self.effector = None
            self._declared_actions = None
            self._target_mapping = None

    def quiesce(self) -> None:
        """Require the driver to confirm prior outputs are finished or cancelled."""
        if self.effector is None:
            raise RuntimeError("Actuator.quiesce called before setup()")
        if self.effector.quiesce() is not None:
            raise TypeError("Effector.quiesce must return None")
