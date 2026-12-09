"""Identity of one configured peer in a particular runtime generation."""

from collections.abc import Mapping
from dataclasses import dataclass
from omnibci.application.plugin_management.identity import is_valid_sha256, valid_engine_revision

from omnibci.application.plugin_management.execution import PluginExecutionReceipt


@dataclass(frozen=True)
class PeerIdentity:
    role: str
    module_revision: str
    engine_revision: str | None
    generation: str
    operation_id: str
    bindings_sha256: str
    expected_content_sha256: tuple[tuple[str, str], ...] | Mapping[str, str] | None = None

    def __post_init__(self):
        if self.role not in {"stimulation", "actuation"}:
            raise ValueError("Unknown peer identity role")
        if (not is_valid_sha256(self.module_revision) or not is_valid_sha256(self.bindings_sha256)
                or not valid_engine_revision(self.role, self.engine_revision)):
            raise ValueError("Peer identity requires module and Engine revisions")
        if not isinstance(self.generation, str) or not self.generation.strip():
            raise ValueError("Peer identity requires a runtime generation")
        if not isinstance(self.operation_id, str) or not self.operation_id.strip():
            raise ValueError("Peer identity requires a preparation operation")
        if self.expected_content_sha256 is not None:
            if isinstance(self.expected_content_sha256, Mapping):
                items = list(self.expected_content_sha256.items())
            elif isinstance(self.expected_content_sha256, tuple):
                items = list(self.expected_content_sha256)
            else:
                raise ValueError("expected_content_sha256 must map slots to SHA-256 digests")
            if not items or any(
                not isinstance(entry, tuple) or len(entry) != 2
                or not isinstance(entry[0], str) or not entry[0] or entry[0] != entry[0].strip()
                or not is_valid_sha256(entry[1])
                for entry in items
            ):
                raise ValueError("expected_content_sha256 must contain valid slot SHA-256 digests")
            slots = [slot for slot, _ in items]
            if len(set(slots)) != len(slots):
                raise ValueError("expected_content_sha256 contains duplicate slots")
            object.__setattr__(self, "expected_content_sha256", tuple(sorted(items)))

    def accepts(self, receipt: PluginExecutionReceipt) -> bool:
        if not (receipt.module == self.role and receipt.module_revision == self.module_revision
                and receipt.engine_revision == self.engine_revision and receipt.generation == self.generation
                and receipt.operation_id == self.operation_id and receipt.bindings_sha256 == self.bindings_sha256):
            return False
        if self.expected_content_sha256 is not None:
            reported = {
                slot: artifact.get("content_sha256")
                for slot, artifact in receipt.artifacts.items()
            }
            if reported != dict(self.expected_content_sha256):
                return False
        return True
