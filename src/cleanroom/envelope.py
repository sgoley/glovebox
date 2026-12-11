"""Nonce-framed untrusted data and bounded tool output spilling."""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from pathlib import Path

DATA_MARKER_STEM = "CLEANROOM_DATA"
NEUTRALIZED_STEM = "cleanroom-data-marker-removed"


@dataclass(frozen=True)
class DataEnvelope:
    nonce: str

    def __init__(self, nonce: str | None = None):
        object.__setattr__(self, "nonce", nonce or secrets.token_hex(16))

    @staticmethod
    def neutralize(text: str) -> str:
        # Ensure a replacement cannot concatenate with adjacent text to recreate stem.
        return text.replace(DATA_MARKER_STEM, NEUTRALIZED_STEM)

    def wrap(self, text: str) -> str:
        payload = self.neutralize(text)
        start = f"[[{DATA_MARKER_STEM} nonce={self.nonce}]]"
        end = f"[[END_{DATA_MARKER_STEM} nonce={self.nonce}]]"
        return f"{start}\n{payload}\n{end}"

    __call__ = wrap


@dataclass(frozen=True)
class SpillResult:
    digest: str
    head: str
    spill_path: str
    byte_count: int


class OutputSpiller:
    def __init__(self, spill_dir: Path, max_bytes: int = 32768):
        self.spill_dir = Path(spill_dir)
        self.max_bytes = max_bytes

    def spill(self, payload: str) -> SpillResult | None:
        encoded = payload.encode("utf-8")
        if len(encoded) <= self.max_bytes:
            return None
        digest = hashlib.sha256(encoded).hexdigest()
        self.spill_dir.mkdir(parents=True, exist_ok=True)
        path = self.spill_dir / f"{digest[:16]}.txt"
        path.write_bytes(encoded)
        return SpillResult(
            digest, encoded[:512].decode("utf-8", errors="replace"), str(path), len(encoded)
        )
