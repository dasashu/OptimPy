"""Step 1 (item 6): the COMMON module settings, shared by every use case (2.1, 2.2 and 2.3).

common_settings(cfg) below is the ONLY place where module AT settings are defined. The one-time
configuration sends them, use case 2.1 re-sends the non-persistent ones after each power-on with
exactly the same values, and the report lists them. No use case defines its own copy, so for
example AT+GTRRCREL=2 (RAI / fast RRC release) is identical in all use cases.

The sequence is exactly the one requested, in this order:
    AT+CFUN=0                        minimum functionality (radio off) while settings are changed
    AT+CGDCONT=1,"IP",""             PDP context 1, IPv4, APN empty = network provided (or the configured APN)
    AT+CEREG=4                       registration URC incl. PSM timers (Active-Time, Periodic-TAU)
    AT+CMEE=2                        verbose error text (+CME ERROR: <text>)
    AT+GTRRCREL=<n>                  local quick RRC release after the last packet; n is computed from
                                     cfg.rrc_release_s so the delay is the same on both modules (2 s: MQ771 n=4, LE270 n=2)
    [PSM yes]  AT+CPSMS=1,,,"11000010","00000011"     T3412 640 h (~1 month), T3324 6 s
               (if ERROR: AT+CPSMS=1,,,"01011111","00000011", T3412 310 h)
    [PSM no]   AT+CPSMS=0                              make sure PSM from an earlier test is off
    [eDRX yes] AT+CEDRXS=1,4,"0101","0001"            Cat-M: 81.92 s cycle (+ PTW nibble)
               AT+CEDRXS=1,5,"0111","0011"            NB-IoT: 122.88 s cycle, 10.24 s PTW
    [eDRX no]  AT+CEDRXS=0                             make sure eDRX from an earlier test is off
    AT+GTSET="IPRFMT",0              received socket data reported as +MIPRUDP / +MIPRTCP with hex data (downlink)
    AT+GTLPMMODE=2,1                 DTR pin controls UART sleep (MQ771; LE270 with sleep_control=dtr)
    [LE270 ats24] AT+GTLPMMODE=0 + ATS24=2   UART sleeps after 2 s without traffic, no DTR needed (DTR low = sleep allowed, high = awake)
    AT+CFUN=1                        full functionality: the module attaches to the network

Module specific notes taken from the supplied manuals:
* AT+GTRRCREL unit: MQ771 = 0.5 s (2 -> 1 s), LE270 = 1 s (2 -> 2 s). On LE270 the value is not kept
  after power loss, so use case 2.1 re-sends the non-persistent common settings after each power on.
* AT+CEDRXS: the 3GPP 27.007 / MQ771 manual syntax has 3 parameters (mode, AcT, cycle). The 4th
  (PTW) parameter is sent as requested; if the module answers ERROR, OptimPy retries without it.
* AT+GTLPMMODE is stored in NV on MQ771 but not on LE270 (re-sent after power on as well).
* LE270 only: the Fibocom sleep guide table 4 lists AT+CSCLK=1 with GTLPMMODE=2,1. The LE manual says
  it has no practical effect on LE series; it is sent for LE270 and an ERROR is tolerated.
"""

from __future__ import annotations  # modern type hints

from dataclasses import dataclass, field  # setting container

from .settings import encode_rrc_release  # seconds -> module specific GTRRCREL value


@dataclass
class ATSetting:
    """One common module setting."""

    name: str  # human readable name shown in the console and report
    commands: list  # command alternatives: the first one the module answers OK to is used
    timeout: float = 3.0  # seconds to wait for the final result code
    tolerated: bool = False  # True = an ERROR does not mark the configuration as failed
    persistent: bool = True  # True = stored in module NV memory and kept over power off
    query: str = ""  # read command used to verify the value after configuration
    applied: str = ""  # filled at run time: the command the module accepted
    readback: str = ""  # filled at run time: answer to the query command
    notes: list = field(default_factory=list)  # filled at run time: fallbacks used


def common_settings(cfg) -> list:
    """Single source of truth for every module setting, in the order requested by the user."""
    le = cfg.module == "LE270"  # some persistence rules differ per module (from the AT manuals)
    rrc_value, rrc_real_s, rrc_note = encode_rrc_release(cfg.module, cfg.rrc_release_s)  # same seconds on every module
    items = [
        ATSetting("PDP context / APN", [f'AT+CGDCONT=1,"IP","{cfg.apn}"'], query="AT+CGDCONT?"),  # stored in NV
        ATSetting("Registration URC (CEREG)", [f"AT+CEREG={cfg.cereg_mode}"], persistent=False, query="AT+CEREG?"),  # not kept over power off
        ATSetting("Error reporting (CMEE)", [f"AT+CMEE={cfg.cmee_mode}"], persistent=False, query="AT+CMEE?"),  # not kept over power off
        ATSetting(f"RAI / fast RRC release {rrc_real_s:g} s (GTRRCREL)", [f"AT+GTRRCREL={rrc_value}"], persistent=False, query="AT+GTRRCREL?",
                  notes=[rrc_note] if rrc_note else []),  # LE270: not saved; MQ771: re-sent to be sure
    ]
    if cfg.psm_enabled:  # PSM = yes
        items.append(ATSetting("PSM timers (CPSMS)", [f'AT+CPSMS=1,,,"{cfg.psm_t3412_bits}","{cfg.psm_t3324_bits}"',  # T3412 ~1 month
                                                      f'AT+CPSMS=1,,,"{cfg.psm_t3412_fallback_bits}","{cfg.psm_t3324_bits}"'],  # fallback 310 h
                               query="AT+CPSMS?"))  # stored in NV
    else:  # PSM = no
        items.append(ATSetting("PSM off (CPSMS)", ["AT+CPSMS=0"], tolerated=True, query="AT+CPSMS?"))  # clear any old NV value
    if cfg.edrx_enabled:  # eDRX = yes: one command per access technology
        for act, rat, cyc, ptw in ((4, "Cat-M", cfg.edrx_catm_cycle, cfg.edrx_catm_ptw), (5, "NB-IoT", cfg.edrx_nb_cycle, cfg.edrx_nb_ptw)):  # Cat-M then NB-IoT
            alts = [f'AT+CEDRXS=1,{act},"{cyc}","{ptw}"'] if cfg.edrx_send_ptw else []  # 4-parameter form (with PTW) first
            alts.append(f'AT+CEDRXS=1,{act},"{cyc}"')  # 3GPP 27.007 3-parameter form as fallback
            items.append(ATSetting(f"eDRX {rat} (CEDRXS)", alts, query="AT+CEDRXS?"))  # stored in NV
    else:  # eDRX = no
        items.append(ATSetting("eDRX off (CEDRXS)", ["AT+CEDRXS=0"], tolerated=True, query="AT+CEDRXS?"))  # clear any old NV value
    items.append(ATSetting("Downlink data format hex (GTSET IPRFMT)", ['AT+GTSET="IPRFMT",0'], tolerated=True, persistent=False))  # +MIPRUDP data hex encoded
    if cfg.uses_ats24():  # LE270 auto mode (Fibocom sleep guide table 4 "Auto mode": AT+GTLPMMODE=0 + ATS24=<s>)
        items.append(ATSetting("UART sleep by idle timer (GTLPMMODE=0)", ["AT+GTLPMMODE=0"], persistent=False, query="AT+GTLPMMODE?"))  # ATS24 only works with main_mode 0
        items.append(ATSetting(f"Auto sleep after {cfg.ats24_idle_s} s idle (ATS24)", [f"ATS24={cfg.ats24_idle_s}"], persistent=False, query="ATS24?"))  # not kept at power down (LE manual 5.1)
    else:  # DTR pin control (MQ771 always; LE270 when sleep_control = dtr)
        items.append(ATSetting("DTR sleep control (GTLPMMODE)", [f"AT+GTLPMMODE={cfg.lpm_dtr_mode}"], persistent=not le, query="AT+GTLPMMODE?"))  # MQ771 NV, LE270 not
        if le:  # LE series only (Fibocom sleep guide, table 4)
            items.append(ATSetting("Sleep enable (CSCLK, LE270)", ["AT+CSCLK=1"], tolerated=True, persistent=False, query="AT+CSCLK?"))  # ERROR tolerated
    return items  # ordered list


def apply_setting(at, setting: ATSetting, log=print) -> bool:
    """Send a setting, trying its alternatives in order. Returns True if one was accepted."""
    for i, command in enumerate(setting.commands):  # each alternative
        last = i == len(setting.commands) - 1  # only the last alternative may count as a failure
        resp = at.send(command, timeout=setting.timeout, quiet_error=(not last) or setting.tolerated)  # send it
        if resp.ok:  # accepted
            setting.applied = command  # remember what the module uses
            return True  # done
        if not last:  # a fallback exists
            text = f"{command} refused by the module ({resp.final}), fallback {setting.commands[i + 1]} used"  # explanation
            setting.notes.append(text)  # record it for the report
            log(f"[CFG] NOTE {setting.name}: {text}")  # console
            at.log("INFO", f"{setting.name}: {text}")  # AT log
    setting.applied = ""  # nothing accepted
    return setting.tolerated  # tolerated settings do not fail the configuration


def run_initial_configuration(at, cfg, log=print) -> dict:
    """Send the common settings once: AT+CFUN=0, every common setting, AT+CFUN=1, then read them back."""
    settings = common_settings(cfg)  # the shared definition
    summary = {"commands": [], "ok": True, "settings": settings}  # result for the HTML report and the use cases
    _send(at, "AT+CFUN=0", 15, False, summary)  # radio off while settings change (detach can take seconds)
    for setting in settings:  # every common setting, in order
        for note in setting.notes:  # module limitation known before sending (e.g. GTRRCREL rounding)
            log(f"[CFG] NOTE {setting.name}: {note}")  # make it visible
            at.log("INFO", f"{setting.name}: {note}")  # and keep it in the AT log
        ok = apply_setting(at, setting, log)  # send it (with fallbacks)
        summary["commands"].append((setting.applied or setting.commands[-1], "OK" if setting.applied else "not accepted"))  # record it
        summary["ok"] = summary["ok"] and ok  # any untolerated failure fails the configuration
    _send(at, "AT+CFUN=1", 15, False, summary)  # radio on: network attach starts
    verify_settings(at, settings)  # read every value back
    resp = at.send("AT+CGMR", timeout=3, quiet_error=True)  # firmware revision for the report
    summary["commands"].append(("AT+CGMR", " | ".join(resp.lines) or resp.final))  # store it
    log("[CFG] Common settings used by every use case:")  # console summary
    for s in settings:  # each setting
        log(f"      {s.name:<36} {s.applied or 'NOT ACCEPTED'}   ({'NV' if s.persistent else 're-sent after power-on'})")  # one line
    return summary  # summary for the report


def verify_settings(at, settings: list) -> None:
    """Read back every setting that has a query command (shown in the report)."""
    for query in dict.fromkeys(s.query for s in settings if s.query):  # each query once, in order
        resp = at.send(query, timeout=3, quiet_error=True)  # read-only, errors tolerated
        answer = " | ".join(resp.lines) or resp.final  # answer text
        for s in settings:  # attach the answer to every setting using this query
            if s.query == query:  # same query
                s.readback = answer  # store it


def _send(at, command: str, timeout: float, tolerated: bool, summary: dict) -> None:
    """Send one command, record the outcome, flag a failure unless the error is tolerated."""
    resp = at.send(command, timeout=timeout, quiet_error=tolerated)  # send it
    summary["commands"].append((command, " | ".join(resp.lines + [resp.final])))  # store result text
    if not resp.ok and not tolerated:  # unexpected failure
        summary["ok"] = False  # mark the configuration as incomplete


def reapply_after_power_on(at, settings: list) -> None:
    """After a power-on (use case 2.1): re-send the NON-persistent common settings with the exact accepted values."""
    for s in settings:  # every common setting
        if not s.persistent and s.applied:  # lost over power off and accepted earlier
            at.send(s.applied, timeout=s.timeout, quiet_error=s.tolerated)  # same command as the initial configuration
