"""Step 1 (item 6): one-time AT configuration of the module.

The sequence is exactly the one requested, in this order:
    AT+CFUN=0                        minimum functionality (radio off) while settings are changed
    AT+CGDCONT=1,"IP",""             PDP context 1, IPv4, APN empty = network provided (or the configured APN)
    AT+CEREG=4                       registration URC incl. PSM timers (Active-Time, Periodic-TAU)
    AT+CMEE=2                        verbose error text (+CME ERROR: <text>)
    AT+GTRRCREL=2                    local quick RRC release (RAI-like fast release after the last packet)
    [PSM yes]  AT+CPSMS=1,,,"11000010","00000011"     T3412 640 h (~1 month), T3324 6 s
               (if ERROR: AT+CPSMS=1,,,"01011111","00000011", T3412 310 h)
    [PSM no]   AT+CPSMS=0                              make sure PSM from an earlier test is off
    [eDRX yes] AT+CEDRXS=1,4,"0101","0001"            Cat-M: 81.92 s cycle (+ PTW nibble)
               AT+CEDRXS=1,5,"0111","0011"            NB-IoT: 122.88 s cycle, 10.24 s PTW
    [eDRX no]  AT+CEDRXS=0                             make sure eDRX from an earlier test is off
    AT+GTLPMMODE=2,1                 DTR pin controls UART sleep (DTR low = sleep allowed, high = awake)
    AT+CFUN=1                        full functionality: the module attaches to the network

Module specific notes taken from the supplied manuals:
* AT+GTRRCREL unit: MQ771 = 0.5 s (2 -> 1 s), LE270 = 1 s (2 -> 2 s). On LE270 the value is not kept
  after power loss, so use case 2.1 re-sends the volatile commands after each power on.
* AT+CEDRXS: the 3GPP 27.007 / MQ771 manual syntax has 3 parameters (mode, AcT, cycle). The 4th
  (PTW) parameter is sent as requested; if the module answers ERROR, OptimPy retries without it.
* AT+GTLPMMODE is stored in NV on MQ771 but not on LE270 (re-sent after power on as well).
* LE270 only: the Fibocom sleep guide table 4 lists AT+CSCLK=1 with GTLPMMODE=2,1. The LE manual says
  it has no practical effect on LE series; it is sent for LE270 and an ERROR is tolerated.
"""

from __future__ import annotations  # modern type hints


def volatile_commands(cfg) -> list:
    """Commands that must be repeated after every power-on (not stored in module NV memory)."""
    cmds = [  # list of (command, timeout s, error tolerated)
        (f"AT+CEREG={cfg.cereg_mode}", 3, False),  # registration URC mode is not kept over power off
        (f"AT+CMEE={cfg.cmee_mode}", 3, False),  # error reporting mode is not kept over power off
        (f"AT+GTRRCREL={cfg.rrc_release_value}", 3, False),  # LE270 does not keep GTRRCREL after power loss
        (f"AT+GTLPMMODE={cfg.lpm_dtr_mode}", 3, False),  # LE270 does not keep GTLPMMODE after power loss
    ]
    if cfg.module == "LE270":  # LE series extra command from the sleep guide
        cmds.append(("AT+CSCLK=1", 3, True))  # enable sleep (ERROR tolerated)
    return cmds  # ordered list


def run_initial_configuration(at, cfg, log=print) -> dict:
    """Send the Step 1 sequence once. Returns a dict summary for the report."""
    summary = {"commands": [], "ok": True}  # result for the HTML report
    seq = []  # ordered list of (command, timeout, error tolerated)
    seq.append(("AT+CFUN=0", 15, False))  # radio off; detach can take several seconds
    seq.append((f'AT+CGDCONT=1,"IP","{cfg.apn}"', 3, False))  # PDP context 1, IPv4, APN
    seq.append((f"AT+CEREG={cfg.cereg_mode}", 3, False))  # CEREG mode 4
    seq.append((f"AT+CMEE={cfg.cmee_mode}", 3, False))  # verbose errors
    seq.append((f"AT+GTRRCREL={cfg.rrc_release_value}", 3, False))  # RRC fast release (RAI)
    if not cfg.psm_enabled:  # question 2 answered no
        seq.append(("AT+CPSMS=0", 3, True))  # PSM off (CPSMS is stored in NV, so clear old settings)
    edrx_cmds = []  # eDRX commands added below
    psm_cmd = f'AT+CPSMS=1,,,"{cfg.psm_t3412_bits}","{cfg.psm_t3324_bits}"'  # requested PSM timers (T3412 ~1 month)
    if cfg.edrx_enabled:  # question 3 answered yes
        for act, cyc, ptw in ((4, cfg.edrx_catm_cycle, cfg.edrx_catm_ptw), (5, cfg.edrx_nb_cycle, cfg.edrx_nb_ptw)):  # Cat-M then NB-IoT
            edrx_cmds.append((act, cyc, ptw))  # remember the values
    for command, timeout, tolerated in seq:  # send the first part of the sequence
        _send(at, command, timeout, tolerated, summary)  # send and record
    if cfg.psm_enabled:  # question 2 answered yes: PSM with T3412 fallback
        resp = at.send(psm_cmd, timeout=3, quiet_error=True)  # try the ~1 month T3412 (unit 110 = 320 h)
        summary["commands"].append((psm_cmd, " | ".join(resp.lines + [resp.final])))  # record it
        if not resp.ok:  # module refused unit 110 (Fibocom PSM guide lists it as LE series only)
            log(f"[CFG] T3412 \"{cfg.psm_t3412_bits}\" refused, retrying with \"{cfg.psm_t3412_fallback_bits}\" (310 h)")  # explain
            _send(at, f'AT+CPSMS=1,,,"{cfg.psm_t3412_fallback_bits}","{cfg.psm_t3324_bits}"', 3, False, summary)  # longest 10 h-unit value
    if cfg.edrx_enabled:  # eDRX commands with PTW fallback
        for act, cyc, ptw in edrx_cmds:  # one command per access technology
            if cfg.edrx_send_ptw:  # try the 4-parameter form first
                resp = at.send(f'AT+CEDRXS=1,{act},"{cyc}","{ptw}"', timeout=3, quiet_error=True)  # with PTW
                summary["commands"].append((resp.command, resp.final))  # record it
                if resp.ok:  # accepted
                    continue  # next access technology
                log("[CFG] Module refused the PTW parameter, retrying AT+CEDRXS without it (3GPP syntax)")  # explain
            _send(at, f'AT+CEDRXS=1,{act},"{cyc}"', 3, False, summary)  # 3GPP 27.007 3-parameter form
    else:  # question 3 answered no
        _send(at, "AT+CEDRXS=0", 3, True, summary)  # eDRX off (stored in NV)
    _send(at, f"AT+GTLPMMODE={cfg.lpm_dtr_mode}", 3, False, summary)  # DTR controls sleep / wake
    if cfg.module == "LE270":  # LE series only
        _send(at, "AT+CSCLK=1", 3, True, summary)  # sleep enable as listed in the sleep guide (ERROR tolerated)
    _send(at, "AT+CFUN=1", 15, False, summary)  # radio on: start network attach
    for query in ("AT+CGMR", "AT+CPSMS?", "AT+CEDRXS?", "AT+GTLPMMODE?", "AT+GTRRCREL?"):  # read back for the report
        resp = at.send(query, timeout=3, quiet_error=True)  # read-only queries, errors tolerated
        summary["commands"].append((query, " | ".join(resp.lines) or resp.final))  # store the answer
    return summary  # summary for the report


def _send(at, command: str, timeout: float, tolerated: bool, summary: dict) -> None:
    """Send one command, record the outcome, flag a failure unless the error is tolerated."""
    resp = at.send(command, timeout=timeout, quiet_error=tolerated)  # send it
    summary["commands"].append((command, " | ".join(resp.lines + [resp.final])))  # store result text
    if not resp.ok and not tolerated:  # unexpected failure
        summary["ok"] = False  # mark the configuration as incomplete


def reapply_volatile(at, cfg) -> None:
    """Re-send the commands that are lost when the module is powered off (use case 2.1)."""
    for command, timeout, tolerated in volatile_commands(cfg):  # each volatile command
        at.send(command, timeout=timeout, quiet_error=tolerated)  # send it
