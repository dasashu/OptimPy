"""Control of the module DTR pin, used to let the module sleep (PSM / eDRX) and to wake it up.

Why DTR (Fibocom "Sleep and Wakeup" application guide, sections 2.1 and 3.1.1):
* AT+GTLPMMODE=2,1 hands UART sleep control to the DTR pin:
  DTR LOW  -> UART idle, the module is allowed to enter sleep (PSM / eDRX deep sleep),
  DTR HIGH -> UART awake, the module answers AT commands.
* MQ771 does not support ATS24 or AT+CSCLK, so DTR is the method for MQ771.
* After DTR goes HIGH, wait about 500 ms before the first AT command.
* MQ771 MAIN_DTR is a 1.8 V input (hardware guide table 11). The ADP board level shifter
  must be used; never drive the module pin with 3.3 V directly.

Who drives DTR:
The PPK2 logic port (D0-D7) is input-only, it cannot output a level (Nordic PPK2 user guide,
"Connectors": digital inputs). OptimPy therefore drives DTR with the DTR line of the
USB-UART that already carries the AT commands (pyserial `ser.dtr`) - on Fibocom ADP/EVB boards
this line is routed through the on-board level shifter to the module DTR. The PPK2 logic input
D0 is wired to the module DTR test point so that every DTR change is recorded on the same time
base as the current. A "manual" backend is available if DTR must be moved by hand (jumper).
"""

from __future__ import annotations  # modern type hints

import time  # delays


class DtrController:
    """Set the module DTR level through the UART DTR line (or ask the operator)."""

    def __init__(self, at_client, backend: str = "uart_dtr", inverted_by_board: bool = False, ppk2=None, settle_s: float = 0.5):
        self.at = at_client  # ATClient whose serial port owns the DTR line
        self.backend = backend  # "uart_dtr" or "manual"
        self.inverted_by_board = inverted_by_board  # True if the ADP board inverts the signal a second time
        self.ppk2 = ppk2  # PPK2Controller used to write chart markers
        self.settle_s = settle_s  # wait after wake-up (Fibocom: 500 ms)
        self.level_high = None  # last level set on the module DTR pin (None = unknown)

    @staticmethod
    def serial_dtr_for(pin_high: bool, inverted_by_board: bool) -> bool:
        """Return the pyserial `dtr` value that produces the wanted pin level.

        A USB-UART asserts DTR (pyserial dtr=True) by pulling its TTL DTR output LOW (RS-232
        convention: asserted = active low). So, without extra inversion, pin HIGH needs dtr=False.
        """
        asserted = not pin_high  # standard USB-UART: asserted DTR = LOW pin
        return (not asserted) if inverted_by_board else asserted  # apply the optional board inversion

    def _set(self, pin_high: bool, reason: str) -> None:
        """Drive the pin and log it in the AT log and on the current chart."""
        if self.backend == "manual":  # operator moves the jumper / switch by hand
            input(f"\n>>> Set module DTR {'HIGH (awake)' if pin_high else 'LOW (sleep allowed)'} and press Enter... ")  # wait for the operator
        else:  # USB-UART DTR line
            self.at.set_dtr(self.serial_dtr_for(pin_high, self.inverted_by_board))  # change the modem-control line (kept over a port reopen)
        self.level_high = pin_high  # remember the level
        text = f"DTR {'HIGH' if pin_high else 'LOW'} ({reason})"  # human readable description
        self.at.log("INFO", text)  # record it in the AT log
        if self.ppk2 is not None:  # PPK2 available
            self.ppk2.mark(text)  # add a marker on the current chart

    def wake(self) -> None:
        """DTR HIGH: module UART leaves idle state (wakes from sleep), then wait 500 ms."""
        self._set(True, "wake module")  # drive HIGH
        time.sleep(self.settle_s)  # Fibocom recommends 500 ms before the first AT command

    def allow_sleep(self) -> None:
        """DTR LOW: module UART goes idle, module may enter PSM / eDRX sleep."""
        self._set(False, "allow sleep")  # drive LOW
