# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0

"""Size-capped rotating log writer and timestamped run directory helpers."""

from __future__ import annotations

import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Self


class RotatingLogWriter:
    """Thread-safe text writer with size-capped file rotation."""

    def __init__(
        self,
        path: Path,
        *,
        max_bytes: int = 10_485_760,
        backup_count: int = 2,
    ) -> None:
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        if backup_count < 0:
            raise ValueError("backup_count must be >= 0")
        self.path = path
        self.max_bytes = max_bytes
        self.backup_count = backup_count
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._file = self.path.open("w", encoding="utf-8", errors="replace")
        self._bytes_written = 0
        self._closed = False

    def write(self, data: str) -> int:
        if not data:
            return 0
        encoded_len = len(data.encode("utf-8", errors="replace"))
        with self._lock:
            if self._closed:
                return 0
            if self._bytes_written > 0 and self._bytes_written + encoded_len > self.max_bytes:
                self._rotate()
            written = self._file.write(data)
            self._file.flush()
            self._bytes_written += encoded_len
            return written

    def flush(self) -> None:
        with self._lock:
            if not self._closed:
                self._file.flush()

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                self._file.close()

    def _rotate(self) -> None:
        self._file.close()
        if self.backup_count > 0:
            for idx in range(self.backup_count, 1, -1):
                src = self._backup_path(idx - 1)
                dst = self._backup_path(idx)
                if src.exists():
                    os.replace(src, dst)
            if self.path.exists():
                os.replace(self.path, self._backup_path(1))
        self._file = self.path.open("w", encoding="utf-8", errors="replace")
        self._bytes_written = 0

    def _backup_path(self, index: int) -> Path:
        return self.path.with_name(f"{self.path.name}.{index}")

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def create_run_log_dir(log_dir: Path, *, now: datetime | None = None) -> Path:
    """Create ``<log_dir>/<YYYYMMDD-HHMMSS>/`` and update ``<log_dir>/latest`` symlink."""

    log_dir.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    run_dir = log_dir / stamp
    suffix = 1
    while run_dir.exists():
        run_dir = log_dir / f"{stamp}-{suffix}"
        suffix += 1
    run_dir.mkdir(parents=True, exist_ok=False)

    latest = log_dir / "latest"
    tmp_link = log_dir / f".latest-{os.getpid()}-{id(run_dir)}"
    try:
        tmp_link.unlink(missing_ok=True)
        os.symlink(run_dir.name, tmp_link)
        os.replace(tmp_link, latest)
    except OSError:
        tmp_link.unlink(missing_ok=True)
        raise
    return run_dir
