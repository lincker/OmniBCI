"""Exact plugin identity shared by profile and signal-preview requests."""
from pydantic import BaseModel, ConfigDict, Field

from omnibci.application.plugin_management.identity import (
    IDENTIFIER_PATTERN,
    PACKAGE_ID_PATTERN,
    VERSION_PATTERN,
)


class PluginSelectionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    package_id: str = Field(min_length=3, max_length=129, pattern=PACKAGE_ID_PATTERN)
    contribution_id: str = Field(min_length=1, max_length=64, pattern=IDENTIFIER_PATTERN)
    version: str = Field(min_length=1, max_length=128, pattern=VERSION_PATTERN)
