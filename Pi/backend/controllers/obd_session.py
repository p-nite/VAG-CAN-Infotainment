"""Keeps the OBD link alive across ignition cycles and Bluetooth drops (ADR-019).

Controller layer, on top of obd_poller.py: the poller asks for PIDs, this module
decides when the session is lost and how to get it back. It never gives up — with
the ignition off it keeps retrying until the car comes back.

Failures are told apart by who failed to answer:
- the ECU (0100 fails, PIDs return NO DATA)  -> ATPC + 0100 on the same port
- the adapter (AT commands time out)         -> close and reopen the serial port
- the serial port itself (OSError)           -> close and reopen the serial port
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable, Iterator

from backend.controllers.obd_poller import DEFAULT_SCHEDULE, ObdPoller, Pid, Sample
from backend.hardware_drivers.elm327 import Elm327, ElmError

# ~3 failed requests ≈ 3 s with ATST FF: short enough to recover quickly after the
# ignition comes back, long enough that one garbled answer does not reset the session.
FAILURES_BEFORE_REINIT = 3
RETRY_DELAY_S = 1.5


@dataclass(frozen=True)
class SessionEvent:
    timestamp: float
    name: str  # port_open | port_open_failed | port_lost | adapter_unresponsive
    #            | session_open | init_failed | session_lost
    detail: str = ""  # error message, or the raw 0100 answer for session_open
    elapsed_s: float | None = None


class ObdSession:
    def __init__(self, open_elm: Callable[[], Elm327],
                 schedule: tuple[Pid, ...] = DEFAULT_SCHEDULE,
                 failures_before_reinit: int = FAILURES_BEFORE_REINIT,
                 retry_delay_s: float = RETRY_DELAY_S,
                 clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep):
        self._open_elm = open_elm  # e.g. lambda: Elm327.open("COM5")
        self._schedule = schedule
        self._failures_before_reinit = failures_before_reinit
        self._retry_delay_s = retry_delay_s
        self._clock = clock
        self._sleep = sleep

    def run(self) -> Iterator[Sample | SessionEvent]:
        """Yield samples while the session is up and events when its state
        changes. Runs until the caller stops iterating (e.g. Ctrl+C)."""
        elm: Elm327 | None = None
        try:
            while True:
                if elm is None:
                    try:
                        elm = self._open_elm()
                    except OSError as error:
                        yield self._event("port_open_failed", str(error))
                        self._sleep(self._retry_delay_s)
                        continue
                    yield self._event("port_open")
                    fresh_port = True

                try:
                    # 1. Adapter side: full setup on a new port, otherwise just ATPC.
                    try:
                        if fresh_port:
                            elm.configure()
                        else:
                            elm.close_protocol()
                    except ElmError as error:
                        yield self._event("adapter_unresponsive", str(error))
                        elm = _close_quietly(elm)
                        self._sleep(self._retry_delay_s)
                        continue
                    fresh_port = False

                    # 2. ECU side: bus init. Fails while the ignition is off.
                    try:
                        opened = elm.open_session()
                    except ElmError as error:
                        yield self._event("init_failed", str(error))
                        self._sleep(self._retry_delay_s)
                        continue
                    yield self._event("session_open", opened.raw, opened.elapsed_s)

                    # 3. Poll until too many requests in a row fail.
                    poller = ObdPoller(elm, self._schedule, self._clock)
                    failures = 0
                    while failures < self._failures_before_reinit:
                        sample = poller.poll_next()
                        yield sample
                        failures = 0 if sample.status == "ok" else failures + 1
                    yield self._event("session_lost", f"{failures} failed requests in a row")

                except OSError as error:  # pyserial's SerialException is an OSError
                    yield self._event("port_lost", str(error))
                    elm = _close_quietly(elm)
                    self._sleep(self._retry_delay_s)
        finally:
            if elm is not None:
                _close_quietly(elm)

    def _event(self, name: str, detail: str = "", elapsed_s: float | None = None) -> SessionEvent:
        return SessionEvent(self._clock(), name, detail, elapsed_s)


def _close_quietly(elm: Elm327) -> None:
    try:
        elm.close()
    except OSError:
        pass  # the port is already gone
    return None
