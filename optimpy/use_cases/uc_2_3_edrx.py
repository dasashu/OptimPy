"""Use case 2.3: Power On -> send UDP data -> eDRX, wake after the wait time (default 4 min), repeat.

Sleep / wake mechanism (Fibocom eDRX guide + Sleep and Wakeup guide):
* Step 1 configured AT+CEDRXS=1,<AcT>,"<cycle>"[,"<PTW>"] and AT+GTLPMMODE=2,1.
* After the UDP datagram the RRC connection is released quickly (AT+GTRRCREL). The module stays
  registered in RRC idle with eDRX: it sleeps deeply and only listens for paging during the PTW
  once per eDRX cycle (81.92 s Cat-M / 122.88 s NB-IoT with the default values). The current trace
  shows a paging "burst" once per eDRX cycle on top of a low floor.
* DTR LOW lets the UART go idle (required for deep sleep). After cfg.sleep_wait_s OptimPy drives
  DTR HIGH, waits 500 ms, checks "AT" -> OK and sends the next datagram.
* While awake, AT+CEDRXRDP is read to show the eDRX values actually granted by the network.
Phases recorded per cycle: wake -> attach -> data_call -> udp_tx -> sleep (RRC release + eDRX idle).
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
from ..settings import EDRX_CYCLE_S  # nibble -> seconds table

NAME = "2.3 Power On -> UDP -> eDRX (DTR wake)"  # title shown in the report


def read_edrx_dynamic(ctx: RunContext) -> str:
    """Read AT+CEDRXRDP: +CEDRXRDP: <AcT>,<requested>,<NW-provided>,<PTW> and decode it."""
    resp = ctx.at.send("AT+CEDRXRDP", timeout=3, quiet_error=True)  # eDRX read dynamic parameters
    line = resp.first("+CEDRXRDP:")  # answer line
    if not line:  # not supported or eDRX not active
        return f"AT+CEDRXRDP -> {resp.final}"  # show the raw outcome
    fields = [f.strip().strip('"') for f in line.split(":", 1)[1].split(",")]  # split the fields
    if len(fields) >= 3 and fields[2] in EDRX_CYCLE_S:  # network provided value present
        text = f'network eDRX "{fields[2]}" = {EDRX_CYCLE_S[fields[2]]} s'  # decoded cycle
        if len(fields) >= 4 and fields[3]:  # PTW present
            text += f', PTW "{fields[3]}"'  # raw PTW nibble (step depends on RAT)
        return text  # decoded text
    return line  # return the raw line if it cannot be decoded


def run(ctx: RunContext) -> list:
    """Run cfg.cycles cycles of use case 2.3 and return the list of CycleResult."""
    cfg, at, ppk, dtr = ctx.cfg, ctx.at, ctx.ppk, ctx.dtr  # short names
    results = []  # one CycleResult per cycle
    if not cfg.edrx_enabled:  # eDRX was answered "no" in Step 1
        ctx.log("[2.3] WARNING: eDRX is disabled in the configuration - the module will use normal DRX")  # warn
    for cycle in range(1, cfg.cycles + 1):  # repeat the use case
        if ctx.stop.is_set():  # Ctrl+C
            break  # leave the loop
        ctx.log(ui.section(f"Use case 2.3 (eDRX) - cycle {cycle}/{cfg.cycles}"))  # banner (Fibocom blue)
        result = CycleResult(index=cycle)  # result container
        ppk.begin_cycle(cycle)  # start recording current for this cycle
        ppk.set_phase("wake")  # wake-up phase
        t0 = time.time()  # wake start
        dtr.wake()  # DTR HIGH + 500 ms: UART leaves idle
        if not at.ping(cfg.wake_timeout_s):  # module must answer within the common wake timeout
            result.notes.append("Module did not answer AT after DTR wake")  # failure reason
        else:  # module awake
            result.timings["wake_s"] = round(time.time() - t0, 2)  # wake latency incl. 500 ms settle
            attach_and_send(ctx, result, cycle)  # registration check, data call, UDP
            result.network["edrx"] = read_edrx_dynamic(ctx)  # granted eDRX parameters
        ppk.set_phase("sleep")  # RRC release + eDRX idle
        dtr.allow_sleep()  # DTR LOW: module may sleep between paging windows
        completed = interruptible_wait(ctx, cfg.sleep_wait_s, f"eDRX sleep, cycle {cycle}")  # 4 minutes by default
        result.measurement = ppk.end_cycle()  # stop recording
        results.append(result)  # store the result
        ctx.log(f"[2.3] Cycle {cycle}: {ui.ok('OK') if result.ok else ui.bad('FAILED')} - "
                f"{result.measurement.charge_uah:.1f} uAh, {result.measurement.energy_mj:.1f} mJ")  # short summary
        if not completed:  # Ctrl+C during the wait
            break  # leave the loop
    dtr.wake()  # leave the module awake at the end so it can be controlled again
    return results  # all cycles
