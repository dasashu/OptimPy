"""OptimPy settings: one configuration object shared by every part of the application.

Every value the user enters in Step 0 / Step 1 is stored in an OptimPyConfig instance.
The instance is saved as JSON in the run folder so a test can be repeated with
`python main.py --config <file>.json` (no questions asked the second time).
"""

from __future__ import annotations  # allow "list[str]" style type hints on older Python 3 versions

import json  # used to save / load the configuration as a JSON file
from dataclasses import dataclass, field, asdict  # dataclass gives us a typed, printable settings container

# ---------------------------------------------------------------------------
# Constant values taken from the Fibocom documentation
# ---------------------------------------------------------------------------

SUPPORTED_MODULES = ("MQ771", "LE270")  # the two modules whose AT guides were supplied with the project

UART_BAUDRATE = 115200  # module MAIN_UART baud rate requested by the user (8N1, no flow control)

USE_CASES = {  # predefined use cases the user picks from in Step 1, question 5
    "2.1": "Power On -> UDP data -> Power Off (PPK2 cuts the module supply)",  # use case 2.1
    "2.2": "Power On -> UDP data -> PSM, wake by DTR after the wait time",  # use case 2.2
    "2.3": "Power On -> UDP data -> eDRX, wake by DTR after the wait time",  # use case 2.3
    "2.4": "Power On -> MQTT connect + publish + close -> PSM / eDRX sleep (common settings), wake by DTR",  # use case 2.4
    "2.5": "Power On with PSM -> deep sleep 5 min -> wake by DTR (no data, measures the PSM floor)",  # use case 2.5
}

# T3412 / Periodic-TAU unit table (bits 8..6 of the GPRS Timer 3 IE, 3GPP TS 24.008 10.5.7.4a,
# also listed in the Fibocom PSM application guide, section 2.1). Values are seconds per unit step.
T3412_UNITS_S = {
    0b000: 10 * 60,  # 000 -> 10 minutes per step
    0b001: 60 * 60,  # 001 -> 1 hour per step
    0b010: 10 * 3600,  # 010 -> 10 hours per step
    0b011: 2,  # 011 -> 2 seconds per step
    0b100: 30,  # 100 -> 30 seconds per step
    0b101: 60,  # 101 -> 1 minute per step
    0b110: 320 * 3600,  # 110 -> 320 hours per step (LE series only according to the guide)
    0b111: None,  # 111 -> timer deactivated
}

# T3324 / Active-Time unit table (bits 8..6 of the GPRS Timer 2 IE, 3GPP TS 24.008 10.5.7.3).
T3324_UNITS_S = {
    0b000: 2,  # 000 -> 2 seconds per step
    0b001: 60,  # 001 -> 1 minute per step
    0b010: 6 * 60,  # 010 -> 1 decihour (6 minutes) per step
    0b111: None,  # 111 -> timer deactivated
}

# eDRX cycle table for E-UTRAN (Requested_eDRX_value, 4-bit nibble, Fibocom eDRX guide section 3.1)
EDRX_CYCLE_S = {
    "0000": 5.12, "0001": 10.24, "0010": 20.48, "0011": 40.96,  # short eDRX cycles
    "0100": 61.44, "0101": 81.92, "0110": 102.4, "0111": 122.88,  # medium eDRX cycles
    "1000": 143.36, "1001": 163.84, "1010": 327.68, "1011": 655.36,  # long eDRX cycles
    "1100": 1310.72, "1101": 2621.44, "1110": 5242.88, "1111": 10485.76,  # very long eDRX cycles
}

# Paging Time Window table (3GPP TS 24.008 table 10.5.5.32): LTE-M uses 1.28 s steps, NB-IoT 2.56 s steps
PTW_STEP_S = {4: 1.28, 5: 2.56}  # key = AcT-type used in AT+CEDRXS (4 = Cat-M / WB-S1, 5 = NB-IoT / NB-S1)


# AT+GTRRCREL=<value> unit per module (AT manuals: MQ771 V1.6 section 5.17, LE series V1.8 section 9.12)
RRC_RELEASE_UNIT_S = {"MQ771": 0.5, "LE270": 1.0}  # seconds per step
RRC_RELEASE_MAX_STEPS = 20  # valid <value> range is 0..20 on both modules (0 = feature off)


def encode_rrc_release(module: str, seconds: float) -> tuple:
    """Convert a delay in seconds into the module specific AT+GTRRCREL value.

    Returns (value, real_seconds, note). The same seconds give the same real delay on every module;
    if the module cannot represent it exactly, the nearest step is used and `note` says so.
    """
    unit = RRC_RELEASE_UNIT_S.get(module, 1.0)  # seconds per step for this module
    value = int(round(seconds / unit))  # nearest number of steps
    value = max(0, min(RRC_RELEASE_MAX_STEPS, value))  # keep inside 0..20
    real = value * unit  # delay the module will really use
    note = "" if abs(real - seconds) < 1e-9 else f"{seconds:g} s not possible on {module} (step {unit:g} s, max {RRC_RELEASE_MAX_STEPS * unit:g} s), using {real:g} s"  # explanation
    return value, real, note  # encoded value, real delay, warning text


def decode_gprs_timer(bits: str, units: dict) -> float | None:
    """Convert an 8-bit timer string such as "01011111" into seconds (None = deactivated)."""
    value = int(bits, 2)  # turn the binary string into an integer (e.g. "00000011" -> 3)
    unit = (value >> 5) & 0b111  # bits 8..6 select the unit
    count = value & 0b11111  # bits 5..1 hold the multiplier (0..31)
    step = units.get(unit)  # look up the number of seconds per step for this unit
    if step is None:  # unit 111 or unknown unit means the timer is switched off
        return None  # report "deactivated"
    return float(step * count)  # final timer value in seconds


def human_time(seconds: float | None) -> str:
    """Format a number of seconds as a short human readable string (e.g. 310 h = 12.9 days)."""
    if seconds is None:  # deactivated timer
        return "deactivated"  # nothing more to say
    if seconds < 120:  # under two minutes: show seconds
        return f"{seconds:g} s"  # e.g. "6 s"
    if seconds < 2 * 3600:  # under two hours: show minutes
        return f"{seconds / 60:g} min"  # e.g. "4 min"
    if seconds < 48 * 3600:  # under two days: show hours
        return f"{seconds / 3600:g} h"  # e.g. "10 h"
    return f"{seconds / 3600:g} h ({seconds / 86400:.1f} days)"  # long timers: hours and days


@dataclass
class OptimPyConfig:
    """All settings gathered in Step 0 and Step 1 - ONE object shared by every use case.

    Module AT settings, RAI, PSM / eDRX timers, UDP server, payload and timeouts are defined here once
    and used identically by use cases 2.1 to 2.5 (README section 8.2 "Common settings").
    """

    # ---------------- Step 0: ports and PPK2 power supply ----------------
    module_port: str = "COM3"  # COM port of the module MAIN_UART on the ADP board (115200 8N1)
    ppk2_port: str = ""  # COM port of the PPK2 ("" = auto-detect with ppk2_api.list_devices())
    ppk2_source_mv: int = 3800  # PPK2 source-meter output voltage in mV (MQ771 VBAT 3.3-4.5 V, typ. 3.8 V)

    # ---------------- Step 1: questions 1 to 5 ----------------
    module: str = "MQ771"  # question 1: module name, MQ771 or LE270
    psm_enabled: bool = False  # question 2: PSM required (yes / no)
    edrx_enabled: bool = False  # question 3: eDRX required (yes / no)
    cycles: int = 3  # question 4: how many times the selected use case is repeated
    use_case: str = "2.1"  # question 5: selected use case ("2.1" to "2.5")

    # ---------------- Step 1, item 6: generic AT start-up values ----------------
    apn: str = ""  # APN written with AT+CGDCONT=1,"IP","<apn>" ("" = network provided APN)
    cereg_mode: int = 4  # AT+CEREG=4 -> URC with Active-Time and Periodic-TAU (PSM information)
    cmee_mode: int = 2  # AT+CMEE=2 -> verbose "+CME ERROR: <text>" error messages
    rrc_release_s: float = 2.0  # RAI / local RRC fast release delay in SECONDS, the same real time on every module
                                # (encoded per module by encode_rrc_release: MQ771 AT+GTRRCREL=4, LE270 AT+GTRRCREL=2)

    # PSM timers (question 2). Defaults are exactly the strings requested by the user.
    psm_t3412_bits: str = "11000010"  # Requested_Periodic-TAU (T3412): unit 110 (320 h) x 2 = 640 h (~26.7 days, closest to 1 month)
    psm_t3412_fallback_bits: str = "01011111"  # used if the module rejects unit 110: unit 010 (10 h) x 31 = 310 h (~12.9 days)
    psm_t3324_bits: str = "00000011"  # Requested_Active-Time (T3324): unit 000 (2 s) x 3 = 6 s (closest to 5 s)

    # eDRX timers (question 3). Defaults are exactly the values requested by the user.
    edrx_catm_cycle: str = "0101"  # Cat-M (AcT 4): 81.92 s eDRX cycle
    edrx_catm_ptw: str = "0001"  # Cat-M paging time window: (1+1) x 1.28 s = 2.56 s
    edrx_nb_cycle: str = "0111"  # NB-IoT (AcT 5): 122.88 s eDRX cycle
    edrx_nb_ptw: str = "0011"  # NB-IoT paging time window: (3+1) x 2.56 s = 10.24 s
    edrx_send_ptw: bool = True  # True = send the 4th (PTW) parameter; on ERROR OptimPy retries without it

    lpm_dtr_mode: str = "2,1"  # AT+GTLPMMODE=2,1 -> DTR pin controls UART sleep: DTR low = sleep, DTR high = awake

    # ---------------- Use case timing ----------------
    sleep_wait_s: float = 240.0  # use cases 2.2 to 2.5: time the module stays in PSM / eDRX before DTR wakes it (4 min; the 2.5 question suggests 5 min)
    off_time_s: float = 10.0  # use case 2.1: time the module stays powered off between two cycles
    boot_timeout_s: float = 30.0  # max time to wait for the module to answer "AT" after power on
    attach_timeout_s: float = 180.0  # max time to wait for +CEREG stat 1 (home) or 5 (roaming)
    wake_settle_s: float = 0.5  # delay after DTR goes high before the first AT command (Fibocom sleep guide 3.1.1)
    wake_timeout_s: float = 10.0  # max time for "AT" -> OK after a DTR wake-up (2.2 to 2.5)
    cereg_poll_s: float = 2.0  # interval between two AT+CEREG? polls while waiting for registration
    data_call_timeout_s: float = 60.0  # max time to wait for "+MIPCALL: <ip>" after AT+MIPCALL=1,<cid>
    socket_timeout_s: float = 15.0  # max time to wait for "+MIPOPEN: <id>,1" after AT+MIPOPEN
    off_record_s: float = 1.0  # use case 2.1: seconds of the powered-off state recorded at the end of each cycle

    # ---------------- UDP traffic ----------------
    udp_server_ip: str = "217.160.51.223"  # public IP of the UDP test server (given by the user, 2026-12-15)
    udp_server_port: int = 2026  # UDP port of the test server
    udp_payload_text: str = "I am OptimPy sending test data"  # text sent in each datagram ({cycle} may be added: replaced by the cycle number)
    udp_socket_id: int = 1  # +MIPOPEN socket id (1..6)
    udp_local_port: int = 0  # +MIPOPEN source (local) port; 0 = field left empty (AT+MIPOPEN=1,,"ip",port,1), module picks one
    # Downlink (server -> module): receive window kept open after every uplink, before the socket / MQTT close
    downlink_wait_s: float = 5.0  # seconds to wait for a UDP reply (+MIPRUDP) or MQTT message (+MQTTMSG); 0 = no window

    # ---------------- MQTT (use case 2.4, Fibocom MTC MQTT AT manual V1.5) ----------------
    mqtt_broker: str = ""  # PLACEHOLDER: broker host name or IP (AT+MQTTOPEN <Remote IP/URL>)
    mqtt_port: int = 1883  # broker port, 1883 = plain MQTT (no TLS)
    mqtt_client_index: int = 1  # Fibocom <Client id>: connection number 1..6
    mqtt_client_id: str = "OptimPy"  # MQTT ClientID string sent to the broker (AT+MQTTUSER <ClientIDStr>)
    mqtt_username: str = ""  # broker user name ("" = anonymous broker)
    mqtt_password: str = ""  # broker password
    mqtt_topic: str = "optimpy/test"  # topic the message is published to
    mqtt_sub_topic: str = "{topic}/ack"  # downlink topic (AT+MQTTSUB), {topic} = mqtt_topic. Fibo Test Server publishes its ACK on <topic>/ack. "" = no subscription
    mqtt_sub_qos: int = 1  # QoS requested for the subscription
    mqtt_qos: int = 1  # QoS 0 (at most once), 1 (at least once, broker PUBACK) or 2 (exactly once)
    mqtt_retain: int = 0  # retain flag: 0 = broker does not keep the message, 1 = keeps it
    mqtt_clean_session: int = 1  # clean session flag in AT+MQTTOPEN (1 = start clean every connection)
    mqtt_keepalive_s: int = 60  # MQTT keep-alive in seconds (1..300 on Fibocom modules)
    mqtt_payload_text: str = "OptimPy MQTT cycle {cycle}"  # message text ({cycle} = cycle number), max 1024 bytes
    mqtt_timeout_s: float = 30.0  # max time to wait for +MQTTOPEN / +MQTTPUB / +MQTTCLOSE results

    # ---------------- DTR control ----------------
    dtr_backend: str = "uart_dtr"  # who drives MAIN_DTR: "uart_dtr" = DTR line of the AT port USB-UART, "aux_serial" = extra USB-UART adapter, "manual". The PPK2 D0 can only READ DTR
    dtr_aux_port: str = ""  # backend aux_serial: COM port of the extra USB-UART adapter whose DTR / RTS pin drives MAIN_DTR (1.8 V!)
    dtr_aux_line: str = "dtr"  # backend aux_serial: "dtr" or "rts" output of that adapter
    sleep_control: str = "auto"  # set by the module choice in Step 0: MQ771 -> "dtr" (AT+GTLPMMODE=2,1 + DTR pin), LE270 -> "ats24" (AT+GTLPMMODE=0 + ATS24 idle timer); "auto" = the same rule
    ats24_idle_s: int = 2  # ATS24: seconds without UART traffic before the module sleeps (LE270: 1..60)
    dtr_self_test: bool = True  # after Step 1, check that DTR LOW really silences the UART and DTR HIGH wakes it
    dtr_inverted_by_board: bool = False  # False: pyserial dtr=True drives the TTL pin LOW (standard USB-UART behaviour)
    ppk2_dtr_channel: int = 0  # PPK2 logic input (D0..D7) wired to the module DTR pin to record its level

    # ---------------- Report ----------------
    battery_mah: float = 2400.0  # battery capacity used for the battery-life projection in the HTML report
    simulate: bool = False  # True = run with the built-in module + PPK2 simulator (no hardware needed)

    extra: dict = field(default_factory=dict)  # free space for future options without breaking old JSON files

    def uses_ats24(self) -> bool:
        """True when the UART sleeps by the ATS24 idle timer instead of the DTR pin (LE270 only; MQ771 has no ATS24)."""
        return self.module == "LE270" and self.sleep_control in ("auto", "ats24")  # MQ771 always uses DTR

    def sub_topic(self) -> str:
        """MQTT downlink topic with {topic} replaced by the publish topic ("" = no subscription)."""
        return self.mqtt_sub_topic.replace("{topic}", self.mqtt_topic)  # e.g. "optimpy/test/ack"

    def missing_server(self) -> str:
        """Return an error text if the server needed by the selected use case is still a placeholder ('' = OK)."""
        if self.simulate:  # the simulator does not need a real server
            return ""  # nothing missing
        if self.use_case == "2.5":  # PSM sleep only: no data, no server
            return ""  # nothing needed
        if self.use_case == "2.4":  # MQTT use case
            return "" if self.mqtt_broker else "mqtt_broker is empty. Set mqtt_broker / mqtt_port to your MQTT broker."  # broker needed
        if self.udp_server_ip in ("", "0.0.0.0"):  # UDP use cases
            return "udp_server_ip is the placeholder 0.0.0.0. Set udp_server_ip / udp_server_port to your UDP server."  # server needed
        return ""  # nothing missing

    def save(self, path: str) -> None:
        """Write the configuration to a JSON file."""
        with open(path, "w", encoding="utf-8") as fh:  # open the file for writing as UTF-8 text
            json.dump(asdict(self), fh, indent=2)  # dump every field, pretty printed

    @classmethod
    def load(cls, path: str) -> "OptimPyConfig":
        """Read a configuration previously written by save()."""
        with open(path, "r", encoding="utf-8") as fh:  # open the JSON file
            data = json.load(fh)  # parse it into a dict
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}  # ignore unknown keys
        return cls(**known)  # build the dataclass from the known keys

    def describe_timers(self) -> dict:
        """Return the PSM / eDRX settings decoded into human readable values (used in console + report)."""
        t3412 = decode_gprs_timer(self.psm_t3412_bits, T3412_UNITS_S)  # decode requested periodic TAU
        t3324 = decode_gprs_timer(self.psm_t3324_bits, T3324_UNITS_S)  # decode requested active time
        return {  # dictionary of label -> text
            "T3412 (Periodic-TAU) requested": f'"{self.psm_t3412_bits}" = {human_time(t3412)}',
            "T3324 (Active-Time) requested": f'"{self.psm_t3324_bits}" = {human_time(t3324)}',
            "eDRX Cat-M requested": f'cycle "{self.edrx_catm_cycle}" = {EDRX_CYCLE_S[self.edrx_catm_cycle]} s, '
                                    f'PTW "{self.edrx_catm_ptw}" = {(int(self.edrx_catm_ptw, 2) + 1) * PTW_STEP_S[4]:g} s',
            "eDRX NB-IoT requested": f'cycle "{self.edrx_nb_cycle}" = {EDRX_CYCLE_S[self.edrx_nb_cycle]} s, '
                                     f'PTW "{self.edrx_nb_ptw}" = {(int(self.edrx_nb_ptw, 2) + 1) * PTW_STEP_S[5]:g} s',
        }
