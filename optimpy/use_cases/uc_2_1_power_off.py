"""Use case 2.1: Power On -> send UDP data -> Power Off.

Every cycle measures a complete "cold" transaction, the way a device that is fully switched off
between reports behaves:
    1. PPK2 DUT power ON (ppk2_api toggle_DUT_power("ON"))         phase "boot"
    2. Wait for "AT" -> OK, re-send non-NV common settings            phase "boot"
    3. Wait for +CEREG stat 1/5 (network attach)                      phase "attach"
    4. AT+MIPCALL=1 (data call)                                       phase "data_call"
    5. AT+MIPOPEN / MIPSEND / MIPPUSH (UDP datagram)                   phase "udp_tx"
       wait up to downlink_wait_s for "+MIPRUDP: ..." (server reply)  phase "rx_wait", then AT+MIPCLOSE
    6. PPK2 DUT power OFF (ppk2_api toggle_DUT_power("OFF"))           phase "off"
    7. Stay off for cfg.off_time_s, then the next cycle starts.
The settings from Step 1 that are stored in module NV memory (CGDCONT, CPSMS, CEDRXS) survive the
power off; the others are re-sent in step 2 with the same values (module_config.reapply_after_power_on).
"""

from __future__ import annotations  # modern type hints

import time  # timing

from .. import ui  # console colours
from .base import RunContext, CycleResult, attach_and_send, interruptible_wait  # shared helpers
from ..module_config import reapply_after_power_on  # re-send the non-NV common settings after power on

NAME = "2.1 Power On -> UDP -> Power Off"  # title shown in the report


def run(ctx: RunContext) -> list:
    """Run cfg.cycles cycles of use case 2.1 and return the list of CycleResult."""
    cfg, at, ppk, dtr = ctx.cfg, ctx.at, ctx.ppk, ctx.dtr  # short names
    results = []  # one CycleResult per cycle
    dtr.wake()  # keep DTR HIGH: the module must stay awake during the whole transaction
    ctx.log("[2.1] Powering the module OFF so every cycle starts from a cold power-on")  # explain
    ppk.power_off()  # module off (it was powered for the Step 1 configuration)
    if not interruptible_wait(ctx, cfg.off_time_s, "Module off before cycle 1"):  # first off period
        return results  # stopped by the user
    for cycle in range(1, cfg.cycles + 1):  # repeat the use case
        if ctx.stop.is_set():  # Ctrl+C
            break  # leave the loop
        ctx.log(ui.section(f"Use case 2.1 - cycle {cycle}/{cfg.cycles}"))  # banner (Fibocom blue)
        result = CycleResult(index=cycle)  # result container
        ppk.begin_cycle(cycle)  # start recording current for this cycle
        ppk.set_phase("boot")  # boot phase
        ppk.power_on()  # PPK2 supplies VBAT: module boots
        t0 = time.time()  # boot start
        if at.ping(cfg.boot_timeout_s):  # wait for the AT interface
            result.timings["boot_s"] = round(time.time() - t0, 2)  # time to first OK
            reapply_after_power_on(at, ctx.settings)  # same common settings as Step 1 (CEREG, CMEE, GTRRCREL, ...)
            attach_and_send(ctx, result, cycle)  # attach + data call + UDP
        else:  # module silent
            result.notes.append(f"No answer to AT within {cfg.boot_timeout_s:.0f} s after power on")  # failure reason
        ppk.set_phase("off")  # off phase (should be ~0 uA)
        ppk.power_off()  # PPK2 removes VBAT: module powered off
        time.sleep(cfg.off_record_s)  # record the off state in the cycle chart (common timing setting)
        result.measurement = ppk.end_cycle()  # stop recording
        results.append(result)  # store the result
        ctx.log(f"[2.1] Cycle {cycle}: {ui.ok('OK') if result.ok else ui.bad('FAILED')} - "
                f"{result.measurement.charge_uah:.1f} uAh, {result.measurement.energy_mj:.1f} mJ")  # short summary
        if cycle < cfg.cycles:  # more cycles to go
            if not interruptible_wait(ctx, cfg.off_time_s, "Module off"):  # off time between cycles
                break  # stopped by the user
    return results  # all cycles
