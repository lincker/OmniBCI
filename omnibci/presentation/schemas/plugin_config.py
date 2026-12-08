"""HTTP contracts for exact plugin profiles and accepted activation snapshots."""
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_serializer
from pydantic_core import PydanticCustomError

from omnibci.domain.classification import MAX_SAFE_TARGET_ID
from omnibci.presentation.schemas.plugin_selection import PluginSelectionResponse
from omnibci.presentation.schemas.signal_setup import ProcessingInputModel


PluginKind = Literal["acquisition", "decoder", "epoch_detector", "filter", "paradigm", "trigger", "effector"]
ConfigurationModule = Literal["acquisition", "processing", "stimulation", "actuation"]


class DecoderChannelRequirementsResponse(BaseModel):
    description: str | None = None
    signal_type: str | None = None
    min_count: int = Field(default=1, ge=1)
    required_names: list[str] = Field(default_factory=list)
    default_names: list[str] = Field(default_factory=list)
    min_sample_rate: float | None = Field(default=None, gt=0)


class DecoderTargetResponse(BaseModel):
    target_id: StrictInt = Field(ge=0, le=MAX_SAFE_TARGET_ID)
    label: str


class EffectorActionResponse(BaseModel):
    action_id: str
    label: str
    description: str | None = None


class TargetBindingModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    target_id: int = Field(ge=0, le=MAX_SAFE_TARGET_ID)
    action_id: str = Field(min_length=1)


class TargetMappingModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal[1] = 1
    bindings: list[TargetBindingModel] = Field(default_factory=list,
        description="Each decoded target_id binds to at most one declared effector action_id.")

    @field_validator("schema_version", mode="before")
    @classmethod
    def integer_version(cls, value):
        if type(value) is not int:
            raise PydanticCustomError("schema_version_type", "schema_version must be the integer 1")
        return value


class PluginConfigurationResponse(BaseModel):
    selection: PluginSelectionResponse
    kind: PluginKind
    label: str
    description: str | None
    schema_: dict[str, Any] | None = Field(alias="schema")
    configuration_version: int | None
    available: bool
    controls: dict[str, dict[str, Any]] = Field(default_factory=dict)
    channel_requirements: DecoderChannelRequirementsResponse | None = None
    targets: list[DecoderTargetResponse] = Field(default_factory=list)
    actions: list[EffectorActionResponse] = Field(default_factory=list)


class PluginProfileResponse(BaseModel):
    format_version: Literal[2] = 2
    profile_id: str
    name: str
    kind: PluginKind
    selection: PluginSelectionResponse
    parameters: dict[str, Any]
    configuration_version: int
    revision: int
    processing_input: ProcessingInputModel | None = None
    target_mapping: TargetMappingModel | None = None


class CreatePluginProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: PluginKind
    selection: PluginSelectionResponse
    name: str = Field(min_length=1, max_length=64)
    parameters: dict[str, Any] = Field(default_factory=dict)
    processing_input: ProcessingInputModel | None = None
    target_mapping: TargetMappingModel | None = None


class UpdatePluginProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(min_length=1, max_length=64)
    parameters: dict[str, Any]
    expected_revision: int = Field(ge=1)
    processing_input: ProcessingInputModel | None = None
    target_mapping: TargetMappingModel | None = None


class ProfileBindingResponse(BaseModel):
    slot: str
    kind: PluginKind
    profile_id: str | None = None
    selection: PluginSelectionResponse
    parameters: dict[str, Any]
    configuration_version: int
    profile_revision: int
    processing_input: ProcessingInputModel | None = None
    target_mapping: TargetMappingModel | None = None

    @model_serializer(mode="wrap")
    def serialize_binding(self, handler):
        data = handler(self)
        if self.processing_input is None:
            data.pop("processing_input", None)
        if self.target_mapping is None:
            data.pop("target_mapping", None)
        return data


class ModuleActivationResponse(BaseModel):
    module: ConfigurationModule
    revision: str | None
    settings: dict[str, Any]
    bindings: list[ProfileBindingResponse]


class EngineSettingsResponse(BaseModel):
    revision: str | None
    settings: dict[str, Any]


class ModuleHistoryResponse(BaseModel):
    entry_id: str
    revision: str
    saved_at: str
    restored_from: str | None = None
    binding_summary: list[str]


class ProfileHistoryResponse(BaseModel):
    profile_id: str
    revision: int
    saved_at: str
    profile: PluginProfileResponse


class RevertModuleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    entry_id: str


class RevertProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: int = Field(ge=1)
    expected_revision: int = Field(ge=1)


class SelectProfileBindingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    slot: str
    profile_id: str
