"""AT command driver for the Fibocom module MAIN_UART with full AT logging.

* A background thread reads every byte the module sends and splits it into lines.
* Every command sent (TX) and every line received (RX), including unsolicited result
  codes (URC) such as +CEREG or +MIPCALL, is written with a millisecond timestamp to
  the AT log file of the run (logs/<run>/at_log.txt).
* send() waits for the final result code (OK / ERROR / +CME ERROR) of a command.
* wait_for() waits for an asynchronous URC (for example "+MIPCALL: <ip>" after
  AT+MIPCALL=1, which the Fibocom TCP/UDP manual describes as an async command).
"""

from __future__ import annotations  # modern type hints

import os  # file renaming for move_log()
import re  # regular expressions used to match URCs
import threading  # reader thread + locks
import time  # timestamps and timeouts
from dataclasses import dataclass, field  # small result container

from . import ui  # console colours

FINAL_OK = ("OK",)  # final result code for success (3GPP TS 27.007 / V.250)
FINAL_ERROR_PREFIXES = ("ERROR", "+CME ERROR", "+CMS ERROR")  # final result codes for failure


@dataclass
class ATResponse:
    """Result of one AT command."""

    command: str  # the command that was sent, e.g. AT+CFUN=1
    lines: list = field(default_factory=list)  # information lines returned before the final result
    ok: bool = False  # True when the final result code was OK
    final: str = ""  # the final result code text (OK, ERROR, +CME ERROR: ...)
    duration_s: float = 0.0  # time between sending the command and the final result
    t_start: float = 0.0  # time.time() when the command was written (used by wait_for(since=...))

    def first(self, prefix: str) -> str | None:
        """Return the first response line that starts with prefix (or None)."""
        for line in self.lines:  # walk through the information lines
            if line.startswith(prefix):  # match on the prefix, e.g. "+CEREG:"
                return line  # first match wins
        return None  # nothing found


class ATClient:
    """Serial AT client. One instance drives the module COM port at 115200 baud."""

    def __init__(self, port: str, log_path: str, baudrate: int = 115200, serial_factory=None, echo_console=True):
        self.port = port  # COM port name chosen by the user in Step 0 (e.g. COM5 or /dev/ttyUSB0)
        self.baudrate = baudrate  # 115200 baud as requested
        self.log_path = log_path  # file that receives every TX / RX line
        self.serial_factory = serial_factory  # optional callable returning a serial-like object (simulator)
        self.echo_console = echo_console  # also print AT traffic on the console
        self.ser = None  # pyserial object, created in open()
        self._log_fh = None  # open handle on the AT log file
        self._log_lock = threading.Lock()  # protects concurrent writes to the log file
        self._cmd_lock = threading.Lock()  # only one AT command may be in flight at a time
        self._lines = []  # pending lines for the command currently waiting in send()
        self._lines_cv = threading.Condition()  # wakes send() when a new line arrives
        self.history = []  # every received line as (timestamp, text): used by wait_for()
        self._history_lock = threading.Lock()  # protects self.history
        self._stop = threading.Event()  # set to stop the reader thread
        self._reader = None  # reader thread object
        self._rx_buffer = b""  # bytes received but not yet terminated by CR/LF
        self.stats = {"commands": 0, "errors": 0, "timeouts": 0}  # counters shown in the HTML report
        self.failed_commands = []  # list of (command, final) for commands that did not return OK
        self.wake_gap_s = None  # ATS24 mode: UART idle time after which the module sleeps (None = DTR mode, no auto wake)
        self._last_traffic = time.time()  # last byte sent or line received (ATS24 idle timer on the host side)
        self._muted = False  # True while ping() retries (keeps the console readable; the file log is complete)
        self._dtr_value = None  # last DTR value requested (re-applied when the port is reopened)
        self._urc_handlers = []  # list of (compiled regex, callback) for unsolicited lines (downlink data, MQTT, ...)

    # ------------------------------------------------------------------ open / close
    def open(self, initial_dtr: bool | None = None, wait_s: float = 0.0) -> None:
        """Open the COM port at 115200 8N1 and start the reader thread.

        wait_s: keep retrying for up to wait_s seconds. Needed when the AT port is the module's own
        USB port: Windows only creates that COM port a few seconds after the module is powered on.
        Raises the last serial error if the port still cannot be opened.
        """
        self._log_fh = open(self.log_path, "a", encoding="utf-8")  # append mode so nothing is ever lost
        self.log("INFO", f"Opening {self.port} at {self.baudrate} baud, 8N1, no flow control")  # header line
        self._dtr_value = initial_dtr  # DTR state to (re)apply whenever the port is opened
        deadline = time.time() + wait_s  # last moment to retry
        while True:  # retry loop
            try:
                self._open_port()  # try to open the port
                break  # opened
            except Exception as exc:  # port missing (not enumerated yet), busy, wrong name ...
                if time.time() >= deadline:  # out of time
                    self.log("INFO", f"Cannot open {self.port}: {exc}")  # record the reason
                    raise  # main.py explains it to the user
                time.sleep(0.5)  # wait and try again
        self._stop.clear()  # make sure the reader runs
        self._reader = threading.Thread(target=self._reader_loop, name="at-reader", daemon=True)  # reader thread
        self._reader.start()  # start reading module output

    def set_dtr(self, value: bool) -> None:
        """Set the pyserial DTR attribute and remember it (re-applied after an automatic reopen)."""
        self._dtr_value = value  # remember
        try:
            if self.ser is not None:  # port object exists
                self.ser.dtr = value  # drive the modem-control line
        except Exception as exc:  # port currently gone (module USB port while the module is off)
            self.log("INFO", f"DTR not applied now ({exc}); it will be applied when the port reopens")  # record

    def _open_port(self) -> None:
        """Create and open the serial object (real port or simulator)."""
        if self.serial_factory is not None:  # simulator requested
            self.ser = self.serial_factory()  # build the fake serial port
            if self._dtr_value is not None:  # apply the wanted DTR level
                self.ser.dtr = self._dtr_value  # fake port attribute
        else:  # real hardware
            import serial  # pyserial, imported here so the simulator works without it installed
            ser = serial.Serial()  # create the object WITHOUT opening it (lets us preset DTR first)
            ser.port = self.port  # COM port name
            ser.baudrate = self.baudrate  # 115200 baud
            ser.bytesize = serial.EIGHTBITS  # 8 data bits
            ser.parity = serial.PARITY_NONE  # no parity
            ser.stopbits = serial.STOPBITS_ONE  # 1 stop bit
            ser.timeout = 0.05  # read() returns after 50 ms if nothing arrives
            ser.write_timeout = 2  # a blocked write raises after 2 s
            ser.rtscts = False  # no hardware flow control (RTS/CTS not used by the ADP wiring)
            if self._dtr_value is not None:  # caller wants a defined DTR state before the port opens
                ser.dtr = self._dtr_value  # pyserial applies this value at open() time
            ser.open()  # actually open the port (raises if missing or busy)
            self.ser = ser  # only replace the object once it is open

    def _reopen(self) -> None:
        """Close the dead port and retry opening it until it is back or close() is called."""
        try:
            if self.ser is not None:  # old handle
                self.ser.close()  # release it
        except Exception:  # already gone
            pass  # ignore
        while not self._stop.is_set():  # until the run ends
            try:
                self._open_port()  # try again
                self.log("INFO", f"{self.port} reopened")  # success
                return  # back in business
            except Exception:  # still missing
                self._stop.wait(0.5)  # wait a little (wakes at once on close())

    def close(self) -> None:
        """Stop the reader thread and close the port and the log file."""
        self._stop.set()  # ask the reader thread to exit
        if self._reader is not None:  # thread was started
            self._reader.join(timeout=2)  # wait for it (max 2 s)
        if self.ser is not None:  # port was opened
            try:
                self.ser.close()  # release the COM port
            except Exception:  # closing a disconnected USB-UART can raise
                pass  # nothing useful to do
        self.log("INFO", "Port closed")  # final log line
        if self._log_fh:  # log file is open
            self._log_fh.close()  # flush and close it
            self._log_fh = None  # mark as closed

    def move_log(self, new_path: str) -> None:
        """Move the AT log to a new file name (used once the use case is known: <usecase>_<datetime>_at_log.txt)."""
        with self._log_lock:  # no line may be written while the file moves
            if self._log_fh:  # log file is open
                self._log_fh.close()  # close it so the file can be renamed (required on Windows)
            os.makedirs(os.path.dirname(new_path) or ".", exist_ok=True)  # make sure the folder exists
            os.replace(self.log_path, new_path)  # rename / move the file, nothing is lost
            self.log_path = new_path  # remember the new name
            self._log_fh = open(new_path, "a", encoding="utf-8")  # continue appending to it

    # ------------------------------------------------------------------ logging
    def log(self, direction: str, text: str) -> None:
        """Write one line to the AT log: '<date time.ms> <DIR> <text>'."""
        now = time.time()  # one clock reading, so seconds and milliseconds always match
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)) + f".{int(now * 1000) % 1000:03d}"  # ms timestamp
        line = f"{stamp} {direction:<4} {text}"  # fixed width direction column (TX / RX / URC / INFO)
        with self._log_lock:  # only one thread writes at a time
            if self._log_fh:  # log file is open
                self._log_fh.write(line + "\n")  # write the line
                self._log_fh.flush()  # flush so the file is complete even after a crash
        if self.echo_console and not self._muted:  # console echo enabled
            print(ui.at_line(direction.strip(), ui.console_at(now, direction.strip(), text)))  # short console form, coloured by direction

    # ------------------------------------------------------------------ reader thread
    def _reader_loop(self) -> None:
        """Continuously read the UART and dispatch complete lines."""
        while not self._stop.is_set():  # until close() is called
            try:
                waiting = self.ser.in_waiting  # number of bytes already received by the driver
                chunk = self.ser.read(waiting or 1)  # read them (or block up to the 50 ms timeout for 1 byte)
            except Exception as exc:  # USB unplugged, port closed while reading, module USB port gone at power off ...
                if not self._stop.is_set():  # unexpected error
                    self.log("INFO", f"Serial port lost ({exc}); reopening automatically when it comes back")  # record it
                    self._reopen()  # wait for the port to come back (e.g. module powered on again)
                continue  # try again / exit
            if not chunk:  # nothing received during the timeout
                continue  # loop again
            self._rx_buffer += chunk  # append to the partial-line buffer
            while True:  # extract every complete line
                match = re.search(rb"\r\n|\r|\n", self._rx_buffer)  # find the next line terminator
                if not match:  # no complete line yet
                    break  # wait for more bytes
                raw = self._rx_buffer[: match.start()]  # bytes before the terminator
                self._rx_buffer = self._rx_buffer[match.end():]  # keep the remainder
                text = raw.decode("utf-8", errors="replace").strip()  # decode, tolerate binary noise
                if text:  # ignore empty lines (modules send CR LF before and after responses)
                    self._dispatch(text)  # handle the line
            if self._rx_buffer.strip() == b">":  # data prompt of AT+MIPSEND=<id>,<len>: no line terminator follows
                self._rx_buffer = b""  # consume it
                self._dispatch(">")  # hand it to send_data()

    def _dispatch(self, text: str) -> None:
        """Store a received line in the history and hand it to a waiting send()."""
        now = time.time()  # reception time
        self._last_traffic = now  # module output also counts as UART activity
        with self._history_lock:  # protect the shared list
            self.history.append((now, text))  # keep it for wait_for()
        with self._lines_cv:  # protect the pending-lines list
            busy = self._cmd_lock.locked()  # is a command currently waiting for its answer?
            self._lines.append(text)  # queue the line for send()
            self._lines_cv.notify_all()  # wake send()
        self.log("RX" if busy else "URC", text)  # lines outside a command are unsolicited result codes
        for regex, callback in list(self._urc_handlers):  # registered unsolicited-indication handlers
            match = regex.match(text)  # does this line belong to the handler?
            if match:  # yes
                try:  # a buggy handler must never kill the reader thread
                    callback(match, text, now)  # handlers run in the reader thread: they must NOT send AT commands
                except Exception as exc:  # report and continue
                    self.log("INFO", f"URC handler error for '{text}': {exc}")  # visible in the AT log

    def add_urc_handler(self, pattern: str, callback) -> None:
        """Call callback(match, line, timestamp) for every received line matching pattern (regex, from line start).

        Used by downlink.DownlinkMonitor for +MIPRUDP / +MIPRTCP / +MQTTMSG / +MQTTBREAK.
        Lines are matched whether they arrive alone (URC) or in the middle of a command answer (RX).
        The callback runs in the reader thread, so it must be quick and must not call send().
        """
        self._urc_handlers.append((re.compile(pattern), callback))  # registered for the rest of the run

    # ------------------------------------------------------------------ commands
    def send(self, command: str, timeout: float = 5.0, quiet_error: bool = False) -> ATResponse:
        """Send one AT command and wait for OK / ERROR / +CME ERROR (or timeout)."""
        with self._cmd_lock:  # one command at a time
            with self._lines_cv:  # reset the pending line list
                self._lines.clear()  # forget lines received before this command
            self._wake_if_idle()  # ATS24 mode: the first byte after a sleep only wakes the UART
            resp = ATResponse(command=command, t_start=time.time())  # result object
            self.log("TX", command)  # log the command
            try:
                self.ser.write((command + "\r").encode("ascii"))  # V.250: commands end with <CR>
                self._last_traffic = time.time()  # restart the idle timer
            except Exception as exc:  # port gone (module off / USB port re-enumerating): no answer possible
                self.log("INFO", f"Write failed ({exc})")  # record it
                time.sleep(min(timeout, 0.5))  # do not spin: callers such as ping() retry
                resp.final = "NO PORT"  # not OK, not a module error
                return resp  # give up on this command
            self.stats["commands"] += 1  # count it
            deadline = resp.t_start + timeout  # absolute timeout
            while True:  # collect lines until a final result arrives
                with self._lines_cv:  # access the pending list
                    if not self._lines:  # nothing new
                        remaining = deadline - time.time()  # time left
                        if remaining <= 0:  # timed out
                            break  # leave the loop
                        self._lines_cv.wait(timeout=min(remaining, 0.2))  # sleep until a line arrives
                        continue  # check again
                    line = self._lines.pop(0)  # oldest pending line
                if line == command:  # module echo (ATE1) - not part of the answer
                    continue  # skip it
                if line in FINAL_OK:  # success
                    resp.ok, resp.final = True, line  # store final result
                    break  # done
                if line.startswith(FINAL_ERROR_PREFIXES):  # failure
                    resp.ok, resp.final = False, line  # store final result
                    break  # done
                resp.lines.append(line)  # intermediate information line (e.g. +CEREG: 4,1,...)
            resp.duration_s = time.time() - resp.t_start  # measure the command duration
            if not resp.final:  # loop ended by timeout
                resp.final = "TIMEOUT"  # mark it
                if not quiet_error:  # expected timeouts (e.g. "AT" polling during boot) are not counted
                    self.stats["timeouts"] += 1  # count it
                self.log("INFO", f"Timeout after {timeout:.1f} s waiting for final result of {command}")  # log it
            if not resp.ok and not quiet_error:  # unexpected error or timeout
                self.stats["errors"] += 1  # count it
                self.failed_commands.append((command, resp.final))  # remember it for the report
            return resp  # hand back the result

    def send_data(self, command: str, data: bytes, timeout: float = 10.0, prompt_timeout: float = 5.0) -> ATResponse:
        """Send a command that answers with the '>' prompt, then the raw data bytes (e.g. AT+MIPSEND=1,11 then 'hello world').

        Returns the response collected after the data (e.g. +MIPPUSH: 1,0 / +MIPSEND: 1,0,2048 / OK).
        """
        with self._cmd_lock:  # one command at a time
            with self._lines_cv:  # reset the pending line list
                self._lines.clear()  # forget lines received before this command
            self._wake_if_idle()  # ATS24 mode: wake the UART first
            resp = ATResponse(command=command, t_start=time.time())  # result object
            self.log("TX", command)  # log the command
            try:
                self.ser.write((command + "\r").encode("ascii"))  # command first
                self._last_traffic = time.time()  # restart the idle timer
            except Exception as exc:  # port gone
                self.log("INFO", f"Write failed ({exc})")  # record it
                resp.final = "NO PORT"  # not OK
                return resp  # give up
            self.stats["commands"] += 1  # count it
            got_prompt = False  # '>' seen?
            deadline = time.time() + prompt_timeout  # time allowed for the prompt
            while not got_prompt:  # wait for '>' (or an error)
                with self._lines_cv:  # access the pending list
                    if not self._lines:  # nothing yet
                        remaining = deadline - time.time()  # time left
                        if remaining <= 0:  # no prompt
                            break  # leave
                        self._lines_cv.wait(timeout=min(remaining, 0.2))  # sleep until a line arrives
                        continue  # check again
                    line = self._lines.pop(0)  # oldest line
                if line == command:  # echo
                    continue  # skip
                if line.startswith(">"):  # data prompt
                    got_prompt = True  # send the data now
                elif line.startswith(FINAL_ERROR_PREFIXES):  # refused
                    resp.final = line  # store
                    break  # stop
                else:  # some other line
                    resp.lines.append(line)  # keep it
            if not got_prompt:  # no prompt: do not send the data
                resp.final = resp.final or "NO PROMPT"  # reason
                self.stats["errors"] += 1  # count it
                self.failed_commands.append((command, resp.final))  # for the report
                self.log("INFO", f"No '>' prompt after {command} ({resp.final})")  # log it
                return resp  # give up
            self.log("TX", "> " + data.decode("utf-8", errors="replace"))  # the data written after the prompt
            self.ser.write(data)  # exactly <len> bytes, no CR
            self._last_traffic = time.time()  # restart the idle timer
            deadline = time.time() + timeout  # time allowed for the final result
            while True:  # collect until OK / ERROR
                with self._lines_cv:  # access the pending list
                    if not self._lines:  # nothing new
                        remaining = deadline - time.time()  # time left
                        if remaining <= 0:  # timed out
                            break  # leave
                        self._lines_cv.wait(timeout=min(remaining, 0.2))  # sleep
                        continue  # check again
                    line = self._lines.pop(0)  # oldest line
                if line in FINAL_OK:  # success
                    resp.ok, resp.final = True, line  # store
                    break  # done
                if line.startswith(FINAL_ERROR_PREFIXES):  # failure
                    resp.final = line  # store
                    break  # done
                resp.lines.append(line)  # +MIPPUSH / +MIPSEND lines
            resp.duration_s = time.time() - resp.t_start  # duration
            if not resp.final:  # timeout
                resp.final = "TIMEOUT"  # mark it
                self.stats["timeouts"] += 1  # count it
            if not resp.ok:  # failure
                self.stats["errors"] += 1  # count it
                self.failed_commands.append((command, resp.final))  # for the report
            return resp  # result

    def wait_for(self, pattern: str, timeout: float, since: float | None = None) -> re.Match | None:
        """Wait until a received line matches the regex pattern (searching lines received after 'since')."""
        regex = re.compile(pattern)  # compile once
        since = time.time() if since is None else since  # default: only new lines
        deadline = time.time() + timeout  # absolute timeout
        index = 0  # position in the history list already checked
        while True:  # poll the history
            with self._history_lock:  # protect the list
                snapshot = self.history[index:]  # lines not yet checked
                index = len(self.history)  # next time start after them
            for stamp, text in snapshot:  # check each new line
                if stamp >= since:  # only lines received after the reference time
                    match = regex.search(text)  # try the pattern
                    if match:  # found it
                        return match  # return the regex match (groups usable by the caller)
            if time.time() >= deadline:  # out of time
                return None  # not found
            time.sleep(0.05)  # poll every 50 ms

    def _wake_if_idle(self) -> None:
        """ATS24 auto-sleep (LE270): if the UART was idle for the ATS24 time, send a wake-up AT first.

        Fibocom Sleep and Wakeup guide 3.1.1: in ATS24 mode, data on the UART wakes the module; the first
        command is used as the wake-up, wait 500 ms before exchanging commands. The answer (if any) is discarded.
        """
        if not self.wake_gap_s or time.time() - self._last_traffic < self.wake_gap_s - 0.3:  # DTR mode or still awake (0.3 s margin)
            return  # nothing to do
        self.log("INFO", f"UART idle > {self.wake_gap_s:g} s (ATS24): wake-up AT, wait 500 ms")  # record it
        try:
            self.ser.write(b"AT\r")  # wake-up command (no answer expected from a sleeping UART)
        except Exception:  # port gone: send() handles it next
            return  # give up waking
        time.sleep(0.5)  # Fibocom: wait 500 ms after the wake-up before the real command
        self._last_traffic = time.time()  # UART is awake now
        with self._lines_cv:  # drop a possible "OK" to the wake-up AT
            self._lines.clear()  # so it is not taken as the answer of the next command

    def ping(self, timeout: float = 30.0) -> bool:
        """Send 'AT' every 0.5 s until OK or timeout (used after power on / wake up)."""
        deadline = time.time() + timeout  # absolute timeout
        tries = 0  # attempts so far
        try:
            while time.time() < deadline:  # keep trying
                tries += 1  # one more attempt
                ok = self.send("AT", timeout=0.5, quiet_error=True).ok  # module answered OK within 0.5 s? (next AT follows at once)
                if ok:  # module ready
                    if tries > 1 and self.echo_console:  # retries were hidden: say how long it took
                        print(ui.at_line("INFO", ui.console_at(time.time(), "INFO", f"module answered after {tries} AT attempts")))  # summary line
                    return True  # done
                if tries == 1 and self.echo_console:  # first miss: explain the silence that follows
                    print(ui.at_line("INFO", ui.console_at(time.time(), "INFO", f"waiting for the module (AT every 0.5 s, max {timeout:.0f} s) ...")))  # one line
                self._muted = True  # hide the next retries on the console (still in the file log)
            return False  # module never answered
        finally:
            self._muted = False  # console echo back to normal
