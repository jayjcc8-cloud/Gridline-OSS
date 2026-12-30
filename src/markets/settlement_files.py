"""Serve the exact workbook bytes verified against the market's retained fingerprint."""

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path


@dataclass(frozen=True)
class RetainedWorkbook:
    path: Path
    missing_message: str
    changed_message: str

    def read(self, fingerprint):
        try:
            content = self.path.read_bytes()
        except (FileNotFoundError, IsADirectoryError) as error:
            raise FileNotFoundError(self.missing_message) from error
        if sha256(content).hexdigest() != fingerprint:
            raise ValueError(self.changed_message)
        return content
