import threading
from datetime import datetime

import pytest
from pydantic import ValidationError

from parkwise.mcp_server.ledger import HEADER, Ledger, ReservationEntry

DAY = dict(reference="dp-000123", kind="day_pass", name="  Ayşe   Demir ", car_plate="34klm482",
           start=datetime(2026, 11, 19), approved_at=datetime(2026, 12, 7, 11, 42, 5))
CHARGE = dict(DAY, reference="CH-000045", kind="charging", start=datetime(2026, 11, 17, 14, 0),
              end=datetime(2026, 11, 17, 14, 30))


def test_lines_follow_the_required_format():
    assert ReservationEntry(**DAY).line() == (
        "Ayşe Demir | 34 KLM 482 | 2026-11-19 (day pass, 24 h from entry) | 2026-12-07 11:42:05 UTC")
    assert ReservationEntry(**CHARGE).line() == (
        "Ayşe Demir | 34 KLM 482 | 2026-11-17 14:00-14:30 (EV charging) | 2026-12-07 11:42:05 UTC")
    assert HEADER == "Name | Car Number | Reservation Period | Approval Time"


@pytest.mark.parametrize("change", [
    {"name": "Evil | Name"}, {"name": "Null\x00Byte"}, {"name": "Robert'); DROP TABLE"}, {"name": "A"},
    {"car_plate": "ABC 123"}, {"car_plate": "34 ABC 123 | x"}, {"reference": "DP-12"},
    {"kind": "charging", "end": None}, {"kind": "charging", "end": datetime(2026, 11, 19)},
    {"kind": "valet"},
])
def test_anything_that_could_break_the_file_is_rejected(change):
    with pytest.raises(ValidationError):
        ReservationEntry(**{**DAY, **change})


def test_each_reference_is_written_once_and_can_be_read_back(tmp_path):
    ledger = Ledger(tmp_path / "reservations.txt")
    assert ledger.record(ReservationEntry(**DAY))[0] == "written"
    assert ledger.record(ReservationEntry(**DAY)) == ("duplicate", ReservationEntry(**DAY).line())
    assert ledger.record(ReservationEntry(**CHARGE))[0] == "written"
    lines = ledger.path.read_text(encoding="utf-8").splitlines()
    assert lines[0] == HEADER and len(lines) == 3
    assert ledger.lookup("ch-000045") == lines[2] and ledger.lookup("DP-999999") is None
    assert ledger.count() == 2


def test_concurrent_writers_never_mix_or_duplicate_lines(tmp_path):
    ledger = Ledger(tmp_path / "reservations.txt")
    entries = [ReservationEntry(**{**DAY, "reference": f"DP-{i:06d}"}) for i in range(40)]

    def write(e):
        Ledger(ledger.path).record(e)  # separate objects, like separate workers sharing the file
        Ledger(ledger.path).record(e)

    threads = [threading.Thread(target=write, args=(e,)) for e in entries]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    lines = ledger.path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 41 and all(line.count(" | ") == 3 for line in lines[1:])


def test_line_breaks_and_extra_spaces_in_a_name_become_single_spaces():
    entry = ReservationEntry(**{**DAY, "name": "Ayşe\n\tDemir"})
    assert entry.name == "Ayşe Demir" and "\n" not in entry.line()
