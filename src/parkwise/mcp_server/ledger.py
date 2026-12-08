"""The reservations file: one line per confirmed reservation.

    Name | Car Number | Reservation Period | Approval Time
    Ayşe Demir | 34 KLM 482 | 2026-11-19 (day pass, 24 h from entry) | 2026-12-07 11:42:05 UTC

Reliability:
- every field is validated, and characters that could break the format ('|', line breaks, control characters)
  are rejected, so one entry is always exactly one line with four fields;
- writes are serialised with a file lock (several workers or containers can share the file), appended,
  flushed and fsynced before success is reported;
- a reservation reference is recorded once: a retry of the same reference returns 'duplicate' and writes
  nothing. The references live in a side file (<name>.refs) so the main file keeps the required format.
"""
from __future__ import annotations

import fcntl
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

HEADER = "Name | Car Number | Reservation Period | Approval Time"
_NAME = re.compile(r"^[^\W\d_]+(?:[ '.\-][^\W\d_]+)*\.?$")  # letters, single spaces, ' . -
_PLATE = re.compile(r"^(0[1-9]|[1-7]\d|8[01]) [A-Z]{1,3} \d{2,4}$")
_REF = re.compile(r"^(DP|CH)-\d{6}$")


class ReservationEntry(BaseModel):
    """A confirmed reservation as sent by the admin agent."""
    reference: str = Field(description="Booking reference, e.g. DP-000123 or CH-000045")
    kind: Literal["day_pass", "charging"]
    name: str = Field(min_length=2, max_length=100, description="Customer's first name and surname")
    car_plate: str = Field(min_length=5, max_length=12, description="Turkish number plate, e.g. 34 ABC 123")
    start: datetime = Field(description="Day pass: the booked date (00:00). Charging: slot start")
    end: datetime | None = Field(default=None, description="Charging: slot end. Not used for a day pass")
    approved_at: datetime = Field(description="When the administrator approved, UTC")

    @field_validator("reference")
    @classmethod
    def _ref(cls, v: str) -> str:
        v = v.strip().upper()
        if not _REF.match(v):
            raise ValueError("reference must look like DP-000123 or CH-000045")
        return v

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = " ".join(v.split())
        if not _NAME.match(v):
            raise ValueError("name may contain only letters, spaces, apostrophes, dots and hyphens")
        return v

    @field_validator("car_plate")
    @classmethod
    def _plate(cls, v: str) -> str:
        v = " ".join(re.sub(r"(\d)([A-Za-z])|([A-Za-z])(\d)", r"\1\3 \2\4", v.strip()).split()).upper()
        if not _PLATE.match(v):
            raise ValueError("car_plate must be a Turkish number plate such as 34 ABC 123")
        return v

    @model_validator(mode="after")
    def _period(self) -> ReservationEntry:
        if self.kind == "charging":
            if self.end is None or self.end <= self.start:
                raise ValueError("a charging reservation needs an end after its start")
            if (self.end - self.start).total_seconds() > 4 * 3600:
                raise ValueError("a charging slot cannot be longer than 4 hours")
        return self

    def period(self) -> str:
        if self.kind == "day_pass":
            return f"{self.start.date().isoformat()} (day pass, 24 h from entry)"
        end = self.end.strftime("%H:%M") if self.end.date() == self.start.date() else f"{self.end:%Y-%m-%d %H:%M}"
        return f"{self.start:%Y-%m-%d %H:%M}-{end} (EV charging)"

    def line(self) -> str:
        return f"{self.name} | {self.car_plate} | {self.period()} | {self.approved_at:%Y-%m-%d %H:%M:%S} UTC"


class Ledger:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.refs_path = self.path.with_name(self.path.name + ".refs")
        self.lock_path = self.path.with_name(self.path.name + ".lock")

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.lock_path, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _refs(self) -> dict[str, int]:
        """reference -> line number (1 = first entry after the header)."""
        if not self.refs_path.exists():
            return {}
        out = {}
        for row in self.refs_path.read_text(encoding="utf-8").splitlines():
            ref, _, n = row.partition("\t")
            if ref:
                out[ref] = int(n or 0)
        return out

    @staticmethod
    def _append(path: Path, text: str) -> None:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())

    def record(self, entry: ReservationEntry) -> tuple[Literal["written", "duplicate"], str]:
        with self._locked():
            refs = self._refs()
            if entry.reference in refs:
                return "duplicate", self.lookup_unlocked(entry.reference) or entry.line()
            if not self.path.exists() or self.path.stat().st_size == 0:
                self._append(self.path, HEADER + "\n")
            line = entry.line()
            self._append(self.path, line + "\n")
            self._append(self.refs_path, f"{entry.reference}\t{len(refs) + 1}\n")
            return "written", line

    def lookup_unlocked(self, reference: str) -> str | None:
        n = self._refs().get(reference.strip().upper())
        if not n or not self.path.exists():
            return None
        lines = self.path.read_text(encoding="utf-8").splitlines()
        return lines[n] if n < len(lines) else None

    def lookup(self, reference: str) -> str | None:
        with self._locked():
            return self.lookup_unlocked(reference)

    def count(self) -> int:
        with self._locked():
            return len(self._refs())


def day_start(d: date) -> datetime:
    return datetime(d.year, d.month, d.day)
