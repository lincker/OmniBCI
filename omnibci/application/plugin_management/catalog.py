"""Static plugin metadata used by configuration use cases."""
from dataclasses import dataclass, field
from typing import Protocol

from omnibci.application.plugin_management.identity import PluginSelection
from omnibci.domain.decoder_input import DecoderChannelRequirements
from omnibci.domain.target_mapping import DecoderTarget, EffectorAction


@dataclass(frozen=True)
class PluginConfiguration:
    selection: PluginSelection
    kind: str
    label: str
    description: str | None
    schema: dict | None
    configuration_version: int | None
    available: bool
    availability_error: str | None = None
    controls: dict = field(default_factory=dict)
    channel_requirements: DecoderChannelRequirements | None = None
    targets: tuple[DecoderTarget, ...] = ()
    actions: tuple[EffectorAction, ...] = ()


class PluginConfigurationCatalog(Protocol):
    def list(self, kind: str) -> list[PluginConfiguration]: ...
    def get(self, kind: str, selection: PluginSelection) -> PluginConfiguration: ...
