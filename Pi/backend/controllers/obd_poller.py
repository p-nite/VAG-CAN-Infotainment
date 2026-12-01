"""Polls the engine ECU through the ELM327 and turns answers into samples.

Controller layer: decides *what* to ask and in which order, and decodes the
answers. Talking to the adapter is delegated to hardware_drivers/elm327.py.
Recording (OBD logger) and pushing to the dashboard (obd_controller.py) are
built on top of the samples this module produces.
"""

from __future__ import annotations

import itertools
import time
from dataclasses import dataclass
from typing import Callable, Iterator

from backend.hardware_drivers.elm327 import Elm327, ElmError


@dataclass(frozen=True)
class Pid:
    command: str  # e.g. "010C" = mode 01, PID 0C
    name: str
    unit: str
    length: int  # data bytes after the "41 0C" header
    decode: Callable[[bytes], float]

    @property
    def answer_header(self) -> str:
        # Positive answers add 0x40 to the mode: "010C" is answered with "410C".
        return f"{int(self.command[:2], 16) + 0x40:02X}{self.command[2:]}"


RPM = Pid("010C", "rpm", "rpm", 2, lambda d: ((d[0] * 256) + d[1]) / 4)
# On this car 010D answers a fixed 8 km/h whatever the real speed (drive log of
# 2026-12-01, ADR-021), so speed comes from the GPS. Kept to re-test the ECU.
SPEED = Pid("010D", "speed", "km/h", 1, lambda d: d[0])

# Each request costs ~0.32 s on this ECU (ADR-019), so every PID added slows
# the others down. Only RPM is polled: ~3 updates/s.
DEFAULT_SCHEDULE = (RPM,)
# For diagnosing the ECU speed signal: RPM twice as often as speed.
WITH_SPEED_SCHEDULE = (RPM, RPM, SPEED)


@dataclass(frozen=True)
class Sample:
    timestamp: float  # wall clock (time.time) when the answer arrived
    pid: Pid
    status: str  # "ok" | "no_data" | "error" | "timeout"
    value: float | None  # decoded value, only when status == "ok"
    raw: str  # what the adapter sent, kept for replay ("" on timeout)
    elapsed_s: float  # request round trip


class ObdPoller:
    """Sends the PIDs of the schedule in a loop, as fast as the ECU answers.
    There is no sleep: the K-line round trip is the rate limit, which is what
    the drive log needs to measure."""

    def __init__(self, elm: Elm327, schedule: tuple[Pid, ...] = DEFAULT_SCHEDULE,
                 clock: Callable[[], float] = time.time):
        self._elm = elm
        self._next_pid = itertools.cycle(schedule)
        self._clock = clock

    def poll_next(self) -> Sample:
        pid = next(self._next_pid)
        start = time.monotonic()
        try:
            response = self._elm.send(pid.command)
        except ElmError:
            return Sample(self._clock(), pid, "timeout", None, "", time.monotonic() - start)

        value = decode(pid, response.lines)
        if value is not None:
            status = "ok"
        elif any("NODATA" in _compact(line) for line in response.lines):
            status = "no_data"  # after an ignition cycle (ADR-019, section 4 reacts to it)
        else:
            status = "error"  # "?", "STOPPED", "BUS ERROR", garbled bytes...
        return Sample(self._clock(), pid, status, value, response.raw, response.elapsed_s)

    def __iter__(self) -> Iterator[Sample]:
        while True:
            yield self.poll_next()


def decode(pid: Pid, lines: tuple[str, ...]) -> float | None:
    """Find the line answering this PID and decode its data bytes.
    Returns None if there is no valid answer."""
    for line in lines:
        compact = _compact(line)
        if not compact.startswith(pid.answer_header):
            continue
        try:
            data = bytes.fromhex(compact[len(pid.answer_header):])
        except ValueError:
            return None  # garbled hex
        if len(data) < pid.length:
            return None
        return pid.decode(data)
    return None


def _compact(text: str) -> str:
    return text.replace(" ", "").upper()
