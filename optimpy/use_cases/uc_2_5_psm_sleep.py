"""Use case 2.5: Power On with PSM -> deep sleep (PSM) for the wait time (default 5 min) -> DTR wake, repeat.

No user data is sent. This use case measures the pure PSM floor (deep sleep current) and the cost of
waking the module with DTR, which is the baseline every other PSM use case builds on.

Sleep / wake mechanism (Fibocom Sleep and Wakeup guide + PSM application guide):
* Step 1 configured AT+CPSMS=1,,,"<T3412>","<T3324>" (common settings) and AT+GTLPMMODE=2,1.
* Cycle 1 starts right after AT+CFUN=1: the module attaches and the network grants the PSM timers.
* Each cycle OptimPy drives DTR HIGH, waits 500 ms and checks "AT" -> OK (module awake), then reads
  AT+CEREG? (a local query, no radio traffic) to confirm registration and the granted PSM timers.
* OptimPy then drives DTR LOW: the UART goes idle, the module stays in RRC idle for T3324
  (Active-Time, default 6 s) and then enters PSM (deep sleep, uA level floor).
* After cfg.sleep_wait_s (default 300 s for this use case, well below T3412) the next cycle wakes it.
  Waking the UART with DTR does not contact the network: the module stays in PSM radio-wise until it
  has data to send or the periodic TAU (T3412) expires.
Phases recorded per cycle: wake -> attach (registration check) -> sleep (T3324 idle + PSM).
Cycle 1 also contains the initial network attach that follows AT+CFUN=1 in Step 1.

AT commands per cycle:
    DTR HIGH, wait 500 ms, AT -> OK                    phase "wake"
    AT+CEREG? until stat 1 / 5 (registered)            phase "attach" (cycle 1: first attach)
    DTR LOW, wait sleep_wait_s (300 s)                 phase "sleep"
"""

from __future__ import annotations  # modern type hints

import time  # timing

from .. import network  # CEREG polling / parsing
from .. import ui  # console colours
from .base import RunContext, CycleResult, interruptible_wait  # shared helpers

NAME = "2.5 Power On -> PSM deep sleep (DTR wake, no data)"  # title shown in the report


def run(ctx: RunContext) -> list:
    """Run cfg.cycles cycles of use case 2.5 and return the list of CycleResult."""
    cfg, at, ppk, dtr = ctx.cfg, ctx.at, ctx.ppk, ctx.dtr  # short names
    results = []  # one CycleResult per cycle
    if not cfg.psm_enabled:  # PSM was answered "no" in Step 1
        ctx.log(ui.warn("[2.5] WARNING: PSM is disabled in the configuration - the module will stay in idle DRX, not deep sleep"))  # warn
    for cycle in range(1, cfg.cycles + 1):  # repeat the use case as many times as requested
        if ctx.stop.is_set():  # Ctrl+C
            break  # leave the loop
        ctx.log(ui.section(f"Use case 2.5 (PSM deep sleep) - cycle {cycle}/{cfg.cycles}"))  # banner (Fibocom blue)
        result = CycleResult(index=cycle)  # result container
        ppk.begin_cycle(cycle)  # start recording current for this cycle
        ppk.set_phase("wake")  # wake-up phase
        t0 = time.time()  # wake start
        dtr.wake()  # DTR HIGH + 500 ms: UART leaves idle, module MCU wakes from PSM
        if not at.ping(cfg.wake_timeout_s):  # module must answer within the common wake timeout
            result.notes.append("Module did not answer AT after DTR wake")  # failure reason
        else:  # module awake
            result.timings["wake_s"] = round(time.time() - t0, 2)  # wake latency incl. 500 ms settle
            ppk.set_phase("attach")  # registration check (cycle 1: the first attach after CFUN=1)
            t1 = time.time()  # start of the check
            reg = network.wait_registered(at, cfg.attach_timeout_s, cfg.cereg_poll_s)  # AT+CEREG? until stat 1 / 5
            result.timings["attach_s"] = round(time.time() - t1, 2)  # host-side duration
            if reg is None:  # not registered: PSM cannot be used
                result.notes.append(f"Not registered after {cfg.attach_timeout_s:.0f} s")  # failure reason
            else:  # registered
                result.network.update({k: v for k, v in reg.items() if k != "stat"})  # TAC, cell, RAT, granted timers
                result.ok = True  # cycle OK = module woke up and is registered
                if cfg.psm_enabled and "active_time" not in result.network:  # CEREG mode 4 shows no granted timers
                    result.notes.append("Network did not return PSM timers in +CEREG (PSM may be refused)")  # warning
                else:  # timers granted
                    result.notes.append("Registered, no data sent: module goes back to PSM")  # info
        result.network["sleep mode"] = "PSM" if cfg.psm_enabled else "idle DRX (PSM disabled)"  # shown in the report
        ppk.set_phase("sleep")  # T3324 active time + PSM deep sleep
        ppk.mark("DTR low (sleep)")  # chart marker
        dtr.allow_sleep()  # DTR LOW: module may enter PSM
        completed = interruptible_wait(ctx, cfg.sleep_wait_s, f"PSM deep sleep, cycle {cycle}")  # 5 minutes by default
        result.measurement = ppk.end_cycle()  # stop recording
        results.append(result)  # store the result
        floor = result.measurement.floor_ua("sleep")  # deep sleep floor of this cycle
        ctx.log(f"[2.5] Cycle {cycle}: {ui.ok('OK') if result.ok else ui.bad('FAILED')} - "
                f"{result.measurement.charge_uah:.1f} uAh, {result.measurement.energy_mj:.1f} mJ"
                + (f", PSM floor {floor:.1f} uA" if floor is not None else ""))  # short summary
        if not completed:  # Ctrl+C during the wait
            break  # leave the loop
    dtr.wake()  # leave the module awake at the end so it can be controlled again
    return results  # all cycles
