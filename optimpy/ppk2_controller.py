"""Nordic Power Profiler Kit II (PPK2) control and measurement.

Uses the open-source Python API for the PPK2 (`pip install ppk2-api`, module `ppk2_api`),
which talks to the PPK2 firmware over its USB CDC serial port, the same protocol used by
nRF Connect for Desktop / Power Profiler app.

Hardware set-up assumed (see README):
* PPK2 in SOURCE METER mode: the PPK2 "VOUT" pin supplies the module VBAT on the ADP board
  (VBAT jumper removed so the ADP board's own supply is not used), GND to GND.
* PPK2 logic input D0 (configurable) wired to the module DTR pin so the DTR level is
  recorded together with the current. The PPK2 logic port is INPUT ONLY (8 digital inputs,
  1.6 V - 5.5 V), it cannot drive DTR - see dtr_control.py for how DTR is driven.

Measurement pipeline:
* PPK2 streams 100 000 samples/s (current in uA + 8 logic bits per sample).
* Samples are reduced to "bins" (default 10 ms): average uA, peak uA, logic bits.
* Every bin is added to the statistics of the current cycle and of the current phase
  (e.g. "boot", "attach", "udp_tx", "sleep"), so charge (uAh) and energy (mJ) are exact
  sums of all samples while memory stays small.
"""

from __future__ import annotations  # modern type hints

import threading  # measurement thread and lock
import time  # sleeps and timestamps
from dataclasses import dataclass, field  # result containers

SAMPLE_RATE_HZ = 100_000  # PPK2 sampling rate: 100 kS/s (Nordic PPK2 user guide)


@dataclass
class PhaseStats:
    """Statistics of one named phase inside a cycle."""

    name: str  # phase name, e.g. "attach"
    t_start_s: float  # start time relative to the cycle start (s)
    t_end_s: float = 0.0  # end time relative to the cycle start (s)
    sum_ua: float = 0.0  # sum of all current samples in uA (sum / rate = charge in uA*s)
    samples: int = 0  # number of samples
    max_ua: float = 0.0  # highest sample in uA

    @property
    def duration_s(self) -> float:
        """Duration of the phase, from sample count (exact with respect to the PPK2 clock)."""
        return self.samples / SAMPLE_RATE_HZ  # samples / (samples per second)

    @property
    def avg_ua(self) -> float:
        """Average current of the phase in uA."""
        return self.sum_ua / self.samples if self.samples else 0.0  # protect against empty phase

    @property
    def charge_uah(self) -> float:
        """Charge drawn during the phase in uAh."""
        return self.sum_ua / SAMPLE_RATE_HZ / 3600.0  # uA*s -> uAh


@dataclass
class CycleMeasurement:
    """Everything measured during one cycle of a use case."""

    index: int  # cycle number (1..N)
    voltage_mv: int  # PPK2 supply voltage during the cycle (mV)
    phases: list = field(default_factory=list)  # list of PhaseStats in time order
    bins: list = field(default_factory=list)  # list of (t_s, avg_uA, max_uA, logic_bits) for the chart
    events: list = field(default_factory=list)  # list of (t_s, text) markers (DTR high, UDP sent, ...)
    sum_ua: float = 0.0  # total of all samples in the cycle (uA)
    samples: int = 0  # total number of samples in the cycle
    max_ua: float = 0.0  # peak current of the cycle (uA)

    @property
    def duration_s(self) -> float:
        """Cycle duration in seconds."""
        return self.samples / SAMPLE_RATE_HZ  # from sample count

    @property
    def avg_ua(self) -> float:
        """Average cycle current in uA."""
        return self.sum_ua / self.samples if self.samples else 0.0  # protect against division by zero

    @property
    def charge_uah(self) -> float:
        """Charge of the whole cycle in uAh."""
        return self.sum_ua / SAMPLE_RATE_HZ / 3600.0  # uA*s -> uAh

    @property
    def energy_mj(self) -> float:
        """Energy of the whole cycle in mJ (charge x supply voltage)."""
        return self.sum_ua / SAMPLE_RATE_HZ * 1e-6 * (self.voltage_mv / 1000.0) * 1000.0  # C x V = J -> mJ

    def phase(self, name: str) -> PhaseStats | None:
        """Merge every phase with this name into one PhaseStats (or None if the phase never ran)."""
        found = [p for p in self.phases if p.name == name]  # all phases with that name
        if not found:  # never ran
            return None  # nothing to merge
        merged = PhaseStats(name=name, t_start_s=found[0].t_start_s, t_end_s=found[-1].t_end_s)  # merged container
        for p in found:  # add each part
            merged.sum_ua += p.sum_ua  # add the current sum
            merged.samples += p.samples  # add the sample count
            merged.max_ua = max(merged.max_ua, p.max_ua)  # keep the peak
        return merged  # merged statistics

    def floor_ua(self, phase_name: str, last_s: float = 30.0) -> float | None:
        """Median of the bin averages over the last `last_s` seconds of a phase (= sleep floor current)."""
        p = self.phase(phase_name)  # find the phase
        if p is None:  # phase did not run
            return None  # no floor
        t0 = max(p.t_start_s, p.t_end_s - last_s)  # start of the window
        values = sorted(b[1] for b in self.bins if t0 <= b[0] <= p.t_end_s)  # bin averages in the window
        if not values:  # empty window
            return None  # no floor
        return values[len(values) // 2]  # median value (robust against paging / TAU spikes)


class PPK2Controller:
    """Wrapper around ppk2_api: power the module, stream samples, compute statistics."""

    def __init__(self, port: str, source_mv: int, bin_ms: int = 10, dtr_channel: int = 0, simulator=None, log=print):
        self.port = port  # PPK2 COM port ("" = auto-detect)
        self.source_mv = source_mv  # supply voltage in mV for source-meter mode
        self.bin_samples = int(SAMPLE_RATE_HZ * bin_ms / 1000)  # samples per bin (1000 for 10 ms)
        self.dtr_channel = dtr_channel  # logic input wired to DTR (0 = D0)
        self.simulator = simulator  # simulator object (None for real hardware)
        self.log = log  # logging function
        self.api = None  # ppk2_api object
        self._lock = threading.Lock()  # protects every statistic below
        self._thread = None  # measurement thread
        self._stop = threading.Event()  # stops the thread
        self._t_samples = 0  # total samples received since start() (time base)
        self._bin = [0.0, 0, 0.0, 0]  # partial bin: [sum_uA, n, max_uA, logic_bits]
        self._cycle = None  # CycleMeasurement in progress (None between cycles)
        self._cycle_t0 = 0  # sample counter value at the start of the current cycle
        self._phase = None  # PhaseStats in progress
        self.run_sum_ua = 0.0  # sum of every sample of the whole run (cycles and set-up)
        self.run_samples = 0  # sample count of the whole run
        self.dut_powered = False  # current state of the PPK2 DUT power switch
        self._last_bits = None  # logic bits of the newest bin (D0..D7)
        self._last_bits_t = 0.0  # host time when that bin was stored

    # ------------------------------------------------------------------ connection
    def connect(self) -> None:
        """Open the PPK2, read its calibration, select source-meter mode and set the voltage."""
        if self.simulator is not None:  # simulation mode
            self.log(f"[PPK2] Simulator in use, source voltage {self.source_mv} mV")  # inform the user
            return  # nothing else to do
        from ppk2_api.ppk2_api import PPK2_MP  # official Python PPK2 API (pip install ppk2-api)
        port = self.port or self.autodetect()  # use the given port or find the PPK2 automatically
        if not port:  # no PPK2 found
            raise RuntimeError("No PPK2 found. Connect the PPK2 USB DATA/POWER port or give its COM port.")  # stop
        self.port = port  # remember the port used
        self.log(f"[PPK2] Opening PPK2 on {port}")  # inform the user
        self.api = PPK2_MP(port, buffer_max_size_seconds=5, buffer_chunk_seconds=0.05, timeout=1, write_timeout=1, exclusive=True)  # threaded reader variant
        modifiers = self.api.get_modifiers()  # read the calibration values stored in the PPK2 (required before measuring)
        if not modifiers:  # wrong port or PPK2 not answering
            raise RuntimeError(f"PPK2 on {port} did not return its calibration data")  # stop
        self.api.use_source_meter()  # source-meter mode: PPK2 supplies the module and measures its current
        self.api.set_source_voltage(self.source_mv)  # set VOUT (800-5000 mV supported by the PPK2)
        self.log(f"[PPK2] Source meter mode, VOUT = {self.source_mv} mV")  # confirm

    @staticmethod
    def autodetect() -> str:
        """Return the first PPK2 COM port found by ppk2_api.list_devices() ('' if none)."""
        try:
            from ppk2_api.ppk2_api import PPK2_API  # import lazily
            devices = PPK2_API.list_devices()  # list ports whose USB description matches the PPK2
            return devices[0] if devices else ""  # first device or empty string
        except Exception:  # library missing or enumeration failed
            return ""  # nothing found

    # ------------------------------------------------------------------ DUT power
    def power_on(self) -> None:
        """Switch the PPK2 VOUT on: the module is powered (Step 0 / start of use case 2.1 cycle)."""
        if self.simulator is not None:  # simulation
            self.simulator.set_power(True)  # power the simulated module
        else:  # real hardware
            self.api.toggle_DUT_power("ON")  # PPK2 command DEVICE_RUNNING_SET = 1
        self.dut_powered = True  # remember the state
        self.mark("PPK2 DUT power ON")  # add a marker to the chart

    def power_off(self) -> None:
        """Switch the PPK2 VOUT off: the module is unpowered (end of use case 2.1 cycle)."""
        if self.simulator is not None:  # simulation
            self.simulator.set_power(False)  # remove simulated power
        else:  # real hardware
            self.api.toggle_DUT_power("OFF")  # PPK2 command DEVICE_RUNNING_SET = 0
        self.dut_powered = False  # remember the state
        self.mark("PPK2 DUT power OFF")  # add a marker to the chart

    # ------------------------------------------------------------------ streaming
    def start(self) -> None:
        """Start continuous measurement in a background thread."""
        if self.simulator is None:  # real hardware
            self.api.start_measuring()  # PPK2 command AVERAGE_START: begin streaming samples
        self._stop.clear()  # allow the loop to run
        target = self._sim_loop if self.simulator is not None else self._hw_loop  # choose the loop
        self._thread = threading.Thread(target=target, name="ppk2-reader", daemon=True)  # create the thread
        self._thread.start()  # start it

    def stop(self) -> None:
        """Stop the measurement thread and the PPK2 stream."""
        self._stop.set()  # ask the thread to exit
        if self._thread is not None:  # thread running
            self._thread.join(timeout=3)  # wait for it
        if self.simulator is None and self.api is not None:  # real hardware
            try:
                self.api.stop_measuring()  # PPK2 command AVERAGE_STOP
            except Exception as exc:  # USB problems while stopping
                self.log(f"[PPK2] stop_measuring failed: {exc}")  # report and continue

    def close(self) -> None:
        """Power the module off and release the PPK2."""
        try:
            if self.dut_powered:  # module still powered
                self.power_off()  # leave the bench in a safe state
        except Exception as exc:  # PPK2 already disconnected
            self.log(f"[PPK2] power_off at exit failed: {exc}")  # report it
        if self.api is not None:  # real hardware
            try:
                self.api.ser.close()  # release the PPK2 COM port
            except Exception:  # ignore errors on exit
                pass  # nothing more to do

    def _hw_loop(self) -> None:
        """Read raw data from the PPK2 and convert it to uA samples + logic bits."""
        while not self._stop.is_set():  # until stop()
            data = self.api.get_data()  # raw bytes collected by the PPK2_MP fetch thread
            if data:  # something arrived
                samples, logic = self.api.get_samples(data)  # convert to uA values and logic bytes
                self._ingest(samples, logic)  # add to the statistics
            else:  # nothing yet
                time.sleep(0.01)  # wait 10 ms

    def _sim_loop(self) -> None:
        """Produce simulated bins in real time (one bin per 10 ms)."""
        t_start = time.time()  # wall-clock reference
        produced = 0  # bins produced so far
        bin_s = self.bin_samples / SAMPLE_RATE_HZ  # bin length in seconds
        while not self._stop.is_set():  # until stop()
            due = int((time.time() - t_start) / bin_s)  # bins that should exist by now
            while produced < due:  # catch up
                avg, peak, bits = self.simulator.current_bin(produced * bin_s, bin_s)  # simulated values
                self._add_bin(avg, peak, bits, self.bin_samples)  # add as one full bin
                produced += 1  # next bin
            time.sleep(0.02)  # 20 ms tick

    def _ingest(self, samples: list, logic: list) -> None:
        """Split a list of samples into bins (fast: uses sum()/max() on slices)."""
        i = 0  # read position in the list
        total = len(samples)  # number of samples received
        while i < total:  # until every sample is used
            need = self.bin_samples - self._bin[1]  # samples still missing in the current bin
            part = samples[i:i + need]  # take up to that many
            self._bin[0] += sum(part)  # add to the bin sum
            self._bin[1] += len(part)  # add to the bin count
            self._bin[2] = max(self._bin[2], max(part))  # update the bin peak
            last = min(i + len(part), len(logic)) - 1  # index of the last logic sample of this slice
            if last >= 0:  # logic data available
                self._bin[3] = logic[last]  # keep the latest logic state
            i += len(part)  # advance
            if self._bin[1] >= self.bin_samples:  # bin complete
                s, n, m, b = self._bin  # unpack
                self._add_bin(s / n, m, b, n)  # store it
                self._bin = [0.0, 0, 0.0, 0]  # start a new bin

    def _add_bin(self, avg_ua: float, max_ua: float, bits: int, n: int) -> None:
        """Add one finished bin to the run, cycle and phase statistics."""
        with self._lock:  # protect shared data
            self._last_bits, self._last_bits_t = bits, time.time()  # newest logic state (used to check DTR on D0)
            self._t_samples += n  # advance the PPK2 time base
            s = avg_ua * n  # sum of the samples in the bin
            self.run_sum_ua += s  # whole-run total
            self.run_samples += n  # whole-run count
            if self._cycle is not None:  # a cycle is being recorded
                t_rel = (self._t_samples - self._cycle_t0) / SAMPLE_RATE_HZ  # time since cycle start
                self._cycle.bins.append((round(t_rel, 3), avg_ua, max_ua, bits))  # chart data
                self._cycle.sum_ua += s  # cycle total
                self._cycle.samples += n  # cycle count
                self._cycle.max_ua = max(self._cycle.max_ua, max_ua)  # cycle peak
                if self._phase is not None:  # a phase is open
                    self._phase.sum_ua += s  # phase total
                    self._phase.samples += n  # phase count
                    self._phase.max_ua = max(self._phase.max_ua, max_ua)  # phase peak
                    self._phase.t_end_s = t_rel  # phase end moves forward

    # ------------------------------------------------------------------ cycle / phase markers
    def _now_rel(self) -> float:
        """Current PPK2 time relative to the cycle start (seconds). Caller holds the lock."""
        return (self._t_samples - self._cycle_t0) / SAMPLE_RATE_HZ  # sample-count based time

    def dtr_level_after(self, t_set: float, timeout: float = 1.5):
        """Level seen on the DTR logic input (D0 by default) in a bin stored after t_set.

        Returns True (high), False (low) or None (no logic data arrived in time, e.g. PPK2 not streaming).
        The 0.1 s margin skips bins that were already in the USB pipeline when DTR changed.
        """
        deadline = time.time() + timeout  # give the stream time to deliver fresh samples
        while time.time() < deadline:  # poll
            with self._lock:  # read consistently
                bits, t = self._last_bits, self._last_bits_t  # newest bin
            if bits is not None and t > t_set + 0.1:  # fresh enough
                return bool((bits >> self.dtr_channel) & 1)  # the DTR channel bit
            time.sleep(0.05)  # wait a little
        return None  # unknown

    def begin_cycle(self, index: int) -> None:
        """Start recording a new cycle."""
        with self._lock:  # protect shared data
            self._cycle = CycleMeasurement(index=index, voltage_mv=self.source_mv)  # new container
            self._cycle_t0 = self._t_samples  # reference sample count
            self._phase = None  # no phase yet

    def set_phase(self, name: str) -> None:
        """Close the current phase and open a new one called `name`."""
        with self._lock:  # protect shared data
            if self._cycle is None:  # no cycle running
                return  # phases only exist inside cycles
            t = self._now_rel()  # current time
            self._phase = PhaseStats(name=name, t_start_s=t, t_end_s=t)  # new phase
            self._cycle.phases.append(self._phase)  # store it in the cycle
            self._cycle.events.append((round(t, 3), f"phase: {name}"))  # chart marker

    def mark(self, text: str) -> None:
        """Add a text marker at the current time (shown on the cycle chart)."""
        with self._lock:  # protect shared data
            if self._cycle is not None:  # inside a cycle
                self._cycle.events.append((round(self._now_rel(), 3), text))  # store the marker

    def end_cycle(self, settle_s: float = 0.2) -> CycleMeasurement:
        """Stop recording the cycle and return its measurement."""
        time.sleep(settle_s)  # let the last samples (USB latency) arrive
        with self._lock:  # protect shared data
            cycle = self._cycle  # finished cycle
            self._cycle = None  # stop recording
            self._phase = None  # no phase open
        return cycle  # hand the result to the use case
