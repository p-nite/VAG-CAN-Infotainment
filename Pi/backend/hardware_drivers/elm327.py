"""Serial link to an ELM327 adapter talking K-line (ISO 9141-2) to the engine ECU.

Hardware driver layer: it only knows how to talk to the adapter (send a command,
wait for the '>' prompt, open the K-line session). Which PIDs to ask for and how
often is decided by the layers above (OBD logger now, obd_controller.py later).
See ADR-019 for the verified init sequence.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

PROMPT = b">"

# Sequence verified on the car (ADR-019). 0100 is sent separately by open_session().
SETUP_COMMANDS = ("ATE0", "ATSP3", "ATST FF")

DEFAULT_TIMEOUT_S = 5.0
RESET_TIMEOUT_S = 5.0
# The ISO 9141-2 5-baud init takes a few seconds before the first answer.
BUS_INIT_TIMEOUT_S = 10.0


class ElmError(Exception):
    """The adapter did not answer as expected."""


@dataclass(frozen=True)
class ElmResponse:
    command: str
    raw: str  # everything the adapter sent before the prompt, kept for replay
    lines: tuple[str, ...]  # non-empty lines, echo removed
    elapsed_s: float  # from writing the command to receiving the prompt


class Elm327:
    """Talks to an ELM327 over any pyserial-like port (read, write, in_waiting,
    reset_input_buffer, close), so tests can pass a fake port."""

    def __init__(self, port, timeout_s: float = DEFAULT_TIMEOUT_S):
        self._port = port
        self._timeout_s = timeout_s

    @classmethod
    def open(cls, device: str, baudrate: int = 38400, timeout_s: float = DEFAULT_TIMEOUT_S) -> "Elm327":
        """Open a serial device: 'COM5' on Windows, '/dev/rfcomm0' on the Pi.
        Over Bluetooth SPP the baud rate is ignored by the adapter."""
        import serial  # imported here so the rest of the module works without pyserial

        return cls(serial.Serial(device, baudrate=baudrate, timeout=0.1), timeout_s)

    def close(self) -> None:
        self._port.close()

    def __enter__(self) -> "Elm327":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def send(self, command: str, timeout_s: float | None = None) -> ElmResponse:
        """Send one command and block until the '>' prompt (or raise on timeout)."""
        self._port.reset_input_buffer()  # drop leftovers from a previous timeout
        start = time.monotonic()
        self._port.write(command.encode("ascii") + b"\r")
        raw = self._read_until_prompt(command, start + (timeout_s or self._timeout_s))
        elapsed = time.monotonic() - start

        # Some clones send NUL bytes; line ends can be \r or \r\n depending on ATL.
        text = raw.decode("ascii", errors="replace").replace("\x00", "")
        lines = [line.strip() for line in text.replace("\n", "\r").split("\r") if line.strip()]
        # Until ATE0 takes effect the adapter echoes the command as the first line.
        if lines and _compact(lines[0]) == _compact(command):
            lines = lines[1:]
        return ElmResponse(command, text, tuple(lines), elapsed)

    def initialize(self) -> ElmResponse:
        """Reset the adapter, apply the verified settings and open the K-line session.
        Returns the 0100 response (supported PIDs)."""
        self.configure()
        return self.open_session()

    def configure(self) -> None:
        """ATZ + verified settings. Only the adapter answers AT commands, so an
        error here means the adapter or the Bluetooth link, never the ECU."""
        reset = self.send("ATZ", RESET_TIMEOUT_S)
        if not any("ELM327" in line for line in reset.lines):
            raise ElmError(f"ATZ: no ELM327 banner, got {reset.lines}")
        for command in SETUP_COMMANDS:
            response = self.send(command)
            if "OK" not in response.lines:
                raise ElmError(f"{command}: expected OK, got {response.lines}")

    def close_protocol(self) -> None:
        """ATPC: drop the stale K-line session the adapter keeps across an
        ignition cycle. Answered by the adapter alone, like configure()."""
        self.send("ATPC")

    def open_session(self) -> ElmResponse:
        """Trigger the ISO 9141-2 bus init with 0100. This is the only step the
        ECU must answer, so an error here means the ECU is off or unreachable."""
        response = self.send("0100", BUS_INIT_TIMEOUT_S)
        if not any(_compact(line).startswith("4100") for line in response.lines):
            raise ElmError(f"bus init failed, got {response.lines}")
        return response

    def _read_until_prompt(self, command: str, deadline: float) -> bytes:
        buffer = bytearray()
        while time.monotonic() < deadline:
            chunk = self._port.read(self._port.in_waiting or 1)
            if chunk:
                buffer += chunk
                if PROMPT in buffer:
                    return bytes(buffer[: buffer.index(PROMPT)])
        raise ElmError(f"{command}: no prompt before timeout, got {bytes(buffer)!r}")


def _compact(text: str) -> str:
    return text.replace(" ", "").upper()


if __name__ == "__main__":
    # Manual check on the car: python elm327.py COM5
    import sys

    if len(sys.argv) != 2:
        sys.exit("usage: python elm327.py <serial device, e.g. COM5 or /dev/rfcomm0>")
    with Elm327.open(sys.argv[1]) as elm:
        supported = elm.initialize()
        print(f"0100 -> {supported.lines} ({supported.elapsed_s:.2f} s)")
        for pid in ("010C", "010D"):
            response = elm.send(pid)
            print(f"{pid} -> {response.lines} ({response.elapsed_s:.2f} s)")
