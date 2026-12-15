"""Use case 2.4: Power On -> MQTT connect + publish + close -> sleep (PSM / eDRX), wake by DTR, repeat.

Same common settings as every other use case (module_config.common_settings). The sleep mode follows
the Step 1 answers that apply to all use cases:
    PSM = yes               -> module sleeps in PSM after T3324 (as in use case 2.2)
    PSM = no,  eDRX = yes   -> module sleeps in eDRX (as in use case 2.3)
    PSM = no,  eDRX = no    -> module stays in normal idle DRX (shown as a warning)

Every AT command of one cycle (Fibocom MTC MQTT application guide V1.3 section 3.1, MQTT AT manual V1.5):
    DTR HIGH, wait 500 ms, AT -> OK                                         phase "wake"
    AT+CEREG? until stat 1 / 5                                              phase "attach"
    AT+CGDCONT? / MIPCALL? / MIPCALL=1,<cid> -> "+MIPCALL: <ip>"                          phase "data_call"
    AT+MQTTUSER=1,"<user>","<password>","<ClientID>"         -> OK          phase "mqtt_tx"
    AT+MQTTOPEN=1,"<broker>",<port>,<clean>,<keepalive>     -> "+MQTTOPEN: 1,1"   (TCP + CONNECT/CONNACK)
    AT+MQTTSUB=1,"<topic>/ack",<qos>                        -> "+MQTTSUB: 1,1"    (downlink subscription)
    AT+MQTTPUB=1,"<topic>",<qos>,<retain>,"<message>"        -> "+MQTTPUB: 1,1"    (1 = published)
    wait up to downlink_wait_s for "+MQTTMSG: 1,<qos>,"<topic>","<payload>""     phase "rx_wait"
    AT+MQTTCLOSE=1                                           -> "+MQTTCLOSE: 1,1"  (DISCONNECT + TCP close)
    [eDRX] AT+CEDRXRDP (granted eDRX values for the report)
    DTR LOW, wait sleep_wait_s (240 s)                                      phase "sleep"
The MQTT connection is closed before every sleep: in PSM the module cannot keep a TCP session alive,
so a new connection per report is the realistic pattern for a battery device.
"""

from __future__ import annotations  # modern type hints

import time  # timing

from .. import ui  # console colours
from .base import RunContext, CycleResult, attach_and_publish, interruptible_wait  # shared helpers
from .uc_2_3_edrx import read_edrx_dynamic  # AT+CEDRXRDP decoding (shared, not duplicated)

NAME = "2.4 Power On -> MQTT publish -> PSM / eDRX (DTR wake)"  # title shown in the report


def sleep_mode(cfg) -> str:
    """Sleep mode used between cycles, derived from the common PSM / eDRX settings."""
    if cfg.psm_enabled:  # PSM has priority: deepest sleep
        return "PSM"  # module sleeps in PSM
    if cfg.edrx_enabled:  # no PSM, eDRX on
        return "eDRX"  # module sleeps in eDRX
    return "idle DRX"  # neither: normal paging every DRX cycle


def run(ctx: RunContext) -> list:
    """Run cfg.cycles cycles of use case 2.4 and return the list of CycleResult."""
    cfg, at, ppk, dtr = ctx.cfg, ctx.at, ctx.ppk, ctx.dtr  # short names
    results = []  # one CycleResult per cycle
    mode = sleep_mode(cfg)  # PSM, eDRX or idle DRX
    ctx.log(f"[2.4] MQTT broker {cfg.mqtt_broker}:{cfg.mqtt_port}, topic {cfg.mqtt_topic}, QoS {cfg.mqtt_qos}, sleep mode {mode}")  # summary
    if mode == "idle DRX":  # no low-power feature enabled
        ctx.log("[2.4] WARNING: PSM and eDRX are both disabled - the module will stay in normal idle DRX")  # warn
    for cycle in range(1, cfg.cycles + 1):  # repeat the use case
        if ctx.stop.is_set():  # Ctrl+C
            break  # leave the loop
        ctx.log(ui.section(f"Use case 2.4 (MQTT, {mode}) - cycle {cycle}/{cfg.cycles}"))  # banner (Fibocom blue)
        result = CycleResult(index=cycle)  # result container
        result.network["sleep mode"] = mode  # shown in the report
        ppk.begin_cycle(cycle)  # start recording current for this cycle
        ppk.set_phase("wake")  # wake-up phase
        t0 = time.time()  # wake start
        dtr.wake()  # DTR HIGH + 500 ms: UART leaves idle, module wakes
        if not at.ping(cfg.wake_timeout_s):  # module must answer within the common wake timeout
            result.notes.append("Module did not answer AT after DTR wake")  # failure reason
        else:  # module awake
            result.timings["wake_s"] = round(time.time() - t0, 2)  # wake latency incl. 500 ms settle
            attach_and_publish(ctx, result, cycle)  # registration, data call, MQTT connect / publish / close
            if mode == "eDRX":  # read the eDRX values granted by the network
                result.network["edrx"] = read_edrx_dynamic(ctx)  # AT+CEDRXRDP
            if mode == "PSM" and "active_time" not in result.network:  # CEREG mode 4 shows no granted timers
                result.notes.append("Network did not return PSM timers in +CEREG (PSM may be refused)")  # warning
        ppk.set_phase("sleep")  # RRC release + PSM / eDRX / idle
        dtr.allow_sleep()  # DTR LOW: module may sleep
        completed = interruptible_wait(ctx, cfg.sleep_wait_s, f"{mode} sleep, cycle {cycle}")  # 4 minutes by default
        result.measurement = ppk.end_cycle()  # stop recording
        results.append(result)  # store the result
        ctx.log(f"[2.4] Cycle {cycle}: {ui.ok('OK') if result.ok else ui.bad('FAILED')} - "
                f"{result.measurement.charge_uah:.1f} uAh, {result.measurement.energy_mj:.1f} mJ")  # short summary
        if not completed:  # Ctrl+C during the wait
            break  # leave the loop
    dtr.wake()  # leave the module awake at the end so it can be controlled again
    return results  # all cycles
