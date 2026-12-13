"""Use case 2.2: Power On -> send UDP data -> PSM, wake after the wait time (default 4 min), repeat.

Sleep / wake mechanism (Fibocom Sleep and Wakeup guide + PSM application guide):
* Step 1 configured AT+CPSMS=1,,,"<T3412>","<T3324>" and AT+GTLPMMODE=2,1.
* After the UDP datagram, AT+GTRRCREL releases the RRC connection quickly (1 s on MQ771, 2 s on LE270).
* OptimPy then drives DTR LOW: the UART goes idle so the module may sleep. The module stays in
  RRC idle for T3324 (Active-Time, default 6 s) and then enters PSM (uA level floor current).
* After cfg.sleep_wait_s (240 s, well below T3412) OptimPy drives DTR HIGH, waits 500 ms, checks
  "AT" -> OK and sends the next datagram. The uplink data makes the module leave PSM with a
  service request (no new attach: the NAS context is kept during PSM).
Phases recorded per cycle: wake -> attach (service request / registration check) -> data_call ->
udp_tx -> sleep (RRC release + T3324 idle + PSM).
Cycle 1 also contains the initial network attach that follows AT+CFUN=1 in Step 1.

UDP send in every cycle (network.py, called through base.attach_and_send):
    AT+CEREG?                                   until stat 1 / 5 (registered)
    AT+MIPCALL? / AT+MIPCALL=1                  data call, wait for "+MIPCALL: <ip>"
    AT+MIPOPEN=1,,"<udp_server_ip>",<port>,1    UDP socket, wait for "+MIPOPEN: 1,1"
    AT+MIPSEND=1,"<payload hex>"                payload into the socket buffer
    AT+MIPPUSH=1,"<udp_server_ip>",<port>       datagram sent, "+MIPPUSH: 1,0" = success
    [receive window]                            up to downlink_wait_s for "+MIPRUDP: ..." (server reply)
    AT+MIPCLOSE=1                               socket closed
"""

from __future__ import annotations  # modern type hints

import time  # timing

from .. import ui  # console colours
from .base import RunContext, CycleResult, attach_and_send, interruptible_wait  # shared helpers

NAME = "2.2 Power On -> UDP -> PSM (DTR wake)"  # title shown in the report


def run(ctx: RunContext) -> list:
    """Run cfg.cycles cycles of use case 2.2 and return the list of CycleResult."""
    cfg, at, ppk, dtr = ctx.cfg, ctx.at, ctx.ppk, ctx.dtr  # short names
    results = []  # one CycleResult per cycle
    if not cfg.psm_enabled:  # PSM was answered "no" in Step 1
        ctx.log("[2.2] WARNING: PSM is disabled in the configuration - the module will stay in idle DRX")  # warn
    for cycle in range(1, cfg.cycles + 1):  # repeat the use case
        if ctx.stop.is_set():  # Ctrl+C
            break  # leave the loop
        ctx.log(ui.section(f"Use case 2.2 (PSM) - cycle {cycle}/{cfg.cycles}"))  # banner (Fibocom blue)
        result = CycleResult(index=cycle)  # result container
        ppk.begin_cycle(cycle)  # start recording current for this cycle
        ppk.set_phase("wake")  # wake-up phase
        t0 = time.time()  # wake start
        dtr.wake()  # DTR HIGH + 500 ms: UART leaves idle, module wakes from PSM
        if not at.ping(cfg.wake_timeout_s):  # module must answer within the common wake timeout
            result.notes.append("Module did not answer AT after DTR wake")  # failure reason
        else:  # module awake
            result.timings["wake_s"] = round(time.time() - t0, 2)  # wake latency incl. 500 ms settle
            attach_and_send(ctx, result, cycle)  # registration check, data call, UDP
            if cfg.psm_enabled and "active_time" not in result.network:  # CEREG mode 4 shows no granted timers
                result.notes.append("Network did not return PSM timers in +CEREG (PSM may be refused)")  # warning
        ppk.set_phase("sleep")  # RRC release + T3324 active time + PSM
        dtr.allow_sleep()  # DTR LOW: module may enter PSM
        completed = interruptible_wait(ctx, cfg.sleep_wait_s, f"PSM sleep, cycle {cycle}")  # 4 minutes by default
        result.measurement = ppk.end_cycle()  # stop recording
        results.append(result)  # store the result
        ctx.log(f"[2.2] Cycle {cycle}: {ui.ok('OK') if result.ok else ui.bad('FAILED')} - "
                f"{result.measurement.charge_uah:.1f} uAh, {result.measurement.energy_mj:.1f} mJ")  # short summary
        if not completed:  # Ctrl+C during the wait
            break  # leave the loop
    dtr.wake()  # leave the module awake at the end so it can be controlled again
    return results  # all cycles
