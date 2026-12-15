"""Control of the module DTR pin, used to let the module sleep (PSM / eDRX) and to wake it up.

Why DTR (Fibocom "Sleep and Wakeup" application guide sections 2.1 / 3.1.1, MQ771 AT manual 4.2):
* AT+GTLPMMODE=2,1 hands UART sleep control to the DTR pin:
  DTR LOW  -> UART idle, the module is allowed to enter sleep (PSM / eDRX deep sleep),
  DTR HIGH -> UART awake, the module answers AT commands.
* MQ771 does not support ATS24 or AT+CSCLK, so the DTR pin is the ONLY sleep control on MQ771.
* After DTR goes HIGH, wait 500 ms before the first AT command.
* MQ771 MAIN_DTR is a 1.8 V input with an internal PULL-DOWN (hardware guide table 11). A pin that
  nobody drives therefore reads LOW = "sleep": the UART then stays idle and AT gets no answer.

Who drives DTR (the PPK2 cannot):
The PPK2 logic port D0..D7 is INPUT ONLY (Nordic PPK2 user guide: "D0-D7 digital input pins").
A wire from D0 to DTR lets OptimPy SEE the DTR level, it cannot CHANGE it. One of these must drive it:
  backend "uart_dtr"   : the DTR line of the USB-UART that carries the AT commands (pyserial ser.dtr),
                         if the ADP / EVB board routes that line (through its 1.8 V level shifter) to MAIN_DTR.
  backend "aux_serial" : a second, small USB-UART adapter used only as a switch: its DTR (or RTS) output,
                         at 1.8 V (e.g. a 1.8 V FTDI cable, or a 3.3 V adapter + level shifter / divider),
                         wired to MAIN_DTR. Set dtr_aux_port (e.g. COM9) and dtr_aux_line ("dtr" or "rts").
  backend "manual"     : OptimPy asks you to move a jumper / switch and press Enter.
  backend "ats24"      : LE270 only, no DTR at all: AT+GTLPMMODE=0 + ATS24=<s> lets the UART sleep after
                         <s> seconds without traffic; the AT client sends a wake-up AT (+500 ms) before the
                         first command after an idle period. wake() / allow_sleep() only mark the chart.
Keep the PPK2 D0 wire on MAIN_DTR in every case: OptimPy reads D0 after every change and warns if
the pin did not follow, and the report shows the real pin level under the current trace.
"""

from __future__ import annotations  # modern type hints

import threading  # background D0 check
import time  # delays


class DtrController:
    """Set the module DTR level and check it on the PPK2 D0 input."""

    def __init__(self, at_client, backend: str = "uart_dtr", inverted_by_board: bool = False, ppk2=None,
                 settle_s: float = 0.5, aux_port: str = "", aux_line: str = "dtr", log=print):
        self.at = at_client  # ATClient (AT log; owns the AT port DTR line for backend uart_dtr)
        self.backend = backend  # "uart_dtr", "aux_serial" or "manual"
        self.inverted_by_board = inverted_by_board  # True if the board / adapter inverts the signal once more
        self.ppk2 = ppk2  # PPK2Controller: chart markers + D0 read-back
        self.settle_s = settle_s  # wait after wake-up (Fibocom: 500 ms)
        self.aux_port = aux_port  # COM port of the extra USB-UART (backend aux_serial)
        self.aux_line = aux_line.lower()  # "dtr" or "rts" output of that adapter
        self.log = log  # console output
        self.aux = None  # pyserial object of the extra adapter
        self.level_high = None  # last level requested on the module DTR pin (None = unknown)
        self.mismatches = 0  # number of times D0 did not show the requested level
        self.checks = 0  # number of D0 read-backs done
        self.verified = None  # result of self_test(): True / False / None (not run)
        self.notes = []  # human readable findings for the report

    @staticmethod
    def serial_dtr_for(pin_high: bool, inverted_by_board: bool) -> bool:
        """Return the pyserial dtr / rts value that produces the wanted pin level.

        A USB-UART asserts DTR / RTS (pyserial True) by pulling its TTL output LOW (RS-232
        convention: asserted = active low). So, without extra inversion, pin HIGH needs False.
        """
        asserted = not pin_high  # standard USB-UART: asserted = LOW pin
        return (not asserted) if inverted_by_board else asserted  # apply the optional inversion

    def open(self) -> None:
        """Open the extra adapter for backend aux_serial (nothing to do for the other backends)."""
        if self.backend != "aux_serial":  # AT port DTR or manual
            return  # nothing to open
        if not self.aux_port:  # adapter port not configured
            raise RuntimeError("dtr_backend is aux_serial but dtr_aux_port is empty (e.g. COM9)")  # explain
        import serial  # pyserial
        ser = serial.Serial()  # not opened yet, so the line level can be preset
        ser.port = self.aux_port  # adapter COM port
        ser.baudrate = 115200  # irrelevant, only the control line is used
        value = self.serial_dtr_for(True, self.inverted_by_board)  # start with the pin HIGH (module awake)
        ser.dtr, ser.rts = (value, False) if self.aux_line == "dtr" else (False, value)  # preset the used line
        ser.open()  # open it
        self.aux = ser  # keep it
        self.at.log("INFO", f"DTR driven by {self.aux_port} {self.aux_line.upper()} line")  # record

    def close(self) -> None:
        """Release the extra adapter."""
        if self.aux is not None:  # opened
            try:
                self.aux.close()  # release the COM port
            except Exception:  # already gone
                pass  # ignore

    def _set(self, pin_high: bool, reason: str) -> None:
        """Drive the pin, log it, mark it on the chart and check it on D0."""
        if self.backend == "ats24":  # no pin: the module sleeps by itself after the ATS24 idle time
            text = ("UART wake (ATS24: the next AT command is preceded by a wake-up AT)" if pin_high
                    else f"UART left idle (ATS24: module sleeps after {self.at.wake_gap_s or 0:g} s without traffic)")  # what happens
            self.level_high = pin_high  # logical state
            self.at.log("INFO", text)  # AT log
            if self.ppk2 is not None:  # chart marker
                self.ppk2.mark("wake" if pin_high else "idle (ATS24)")  # short label
            return  # nothing to drive
        t_set = time.time()  # moment of the change (for the D0 read-back)
        value = self.serial_dtr_for(pin_high, self.inverted_by_board)  # pyserial value for this level
        if self.backend == "manual":  # operator moves the jumper / switch by hand
            if pin_high:  # wake-up instruction
                what = "HIGH = connect MAIN_DTR to the 1.8 V supply (module wakes up)"  # 1.8 V, never 3.3 V
            else:  # sleep instruction
                what = "LOW  = connect MAIN_DTR to GND, or just remove the 1.8 V wire (module may sleep)"  # pull-down keeps it low
            print("\a")  # console bell so the operator notices
            input(f"\n>>> MANUAL DTR: set {what}, then press Enter ... ")  # wait for the operator
            t_set = time.time()  # the change happened when Enter was pressed
        elif self.backend == "aux_serial" and self.aux is not None:  # extra adapter
            if self.aux_line == "rts":  # RTS output used
                self.aux.rts = value  # drive RTS
            else:  # DTR output used
                self.aux.dtr = value  # drive DTR
        else:  # DTR line of the AT port USB-UART
            self.at.set_dtr(value)  # change the modem-control line (kept over a port reopen)
        self.level_high = pin_high  # remember the level
        text = f"DTR {'HIGH' if pin_high else 'LOW'} ({reason})"  # human readable description
        self.at.log("INFO", text)  # record it in the AT log
        if self.ppk2 is not None:  # PPK2 available
            self.ppk2.mark(text)  # add a marker on the current chart
            threading.Thread(target=self._check_d0, args=(pin_high, t_set), daemon=True).start()  # check D0 in the background (no added delay)

    def _check_d0(self, pin_high: bool, t_set: float) -> None:
        """Compare the PPK2 D0 level with the requested level and warn on a mismatch."""
        seen = self.ppk2.dtr_level_after(t_set)  # level of a bin received after the change
        if seen is None:  # no logic data (PPK2 not streaming yet)
            return  # nothing to compare
        self.checks += 1  # one more check
        if seen != pin_high:  # pin did not follow
            self.mismatches += 1  # count it
            msg = (f"PPK2 D{self.ppk2.dtr_channel} reads {'HIGH' if seen else 'LOW'} after OptimPy set DTR "
                   f"{'HIGH' if pin_high else 'LOW'}: the DTR signal is not reaching the module pin (check backend / wiring / dtr_inverted_by_board)")  # explanation
            self.at.log("INFO", "WARNING " + msg)  # AT log
            if self.mismatches <= 3:  # do not flood the console
                self.log("[DTR] WARNING: " + msg)  # console
            if msg not in self.notes:  # once in the report
                self.notes.append(msg)  # remember

    def wake(self) -> None:
        """DTR HIGH: module UART leaves idle state (wakes from sleep), then wait 500 ms."""
        self._set(True, "wake module")  # drive HIGH
        if self.backend != "ats24":  # ATS24: the AT client waits 500 ms after its wake-up AT itself
            time.sleep(self.settle_s)  # Fibocom recommends 500 ms before the first AT command

    def allow_sleep(self) -> None:
        """DTR LOW: module UART goes idle, module may enter PSM / eDRX sleep."""
        self._set(False, "allow sleep")  # drive LOW

    def self_test(self) -> bool:
        """Prove that DTR really controls the module (run once, after AT+GTLPMMODE=2,1 is set).

        1. DTR LOW, wait 1.5 s, send AT: a module whose UART went idle must NOT answer.
        2. DTR HIGH, wait 500 ms, send AT: it must answer OK again.
        If the module still answers with DTR LOW, the DTR signal does not reach MAIN_DTR.
        """
        if self.backend == "ats24":  # no DTR used
            self.notes.append("Sleep control: ATS24 idle timer (LE270), DTR not used")  # report
            return True  # nothing to test
        self.log("[DTR] Self-test: DTR LOW must silence the UART, DTR HIGH must wake it ...")  # announce
        self.allow_sleep()  # pin LOW
        time.sleep(1.5)  # time for the UART to go idle
        answered_low = self.at.send("AT", timeout=1.0, quiet_error=True).ok  # should be False
        self.wake()  # pin HIGH + 500 ms
        answered_high = self.at.ping(5.0)  # should be True
        if answered_high and not answered_low:  # expected behaviour
            self.verified = True  # DTR works
            self.notes.append("DTR self-test passed: UART silent with DTR LOW, answers with DTR HIGH")  # report
            self.log("[DTR] Self-test passed: DTR controls the module sleep.")  # console
        else:  # something is wrong
            self.verified = False  # DTR does not work as expected
            if answered_low:  # the module ignored DTR LOW
                why = ("module still answered AT with DTR LOW: DTR is not reaching MAIN_DTR (the PPK2 D0 can only read it, "
                       "it cannot drive it), or AT+GTLPMMODE=2,1 was not accepted. The module will NOT sleep in this run.")  # reason
            else:  # the module did not come back
                why = ("module stopped answering once DTR sleep control was on and did not wake with DTR HIGH: MAIN_DTR stays LOW "
                       "(it has a pull-down). The PPK2 D0 can only read DTR; drive it with the USB-UART / an adapter, or check dtr_inverted_by_board.")  # reason
            self.notes.append("DTR self-test FAILED: " + why)  # report
            self.log("[DTR] Self-test FAILED: " + why)  # console
        return bool(self.verified)  # outcome
