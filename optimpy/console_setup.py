"""Interactive questions for Step 0 (ports) and Step 1 (module, PSM, eDRX, cycles, use case).

Every question shows a default in [brackets]; pressing Enter keeps it.
"""

from __future__ import annotations  # modern type hints

from . import ui  # console colours
from .settings import OptimPyConfig, SUPPORTED_MODULES, USE_CASES, EDRX_CYCLE_S  # settings and tables


def ask(prompt: str, default=None, choices=None, cast=str):
    """Ask one question until a valid answer is given."""
    while True:  # repeat on invalid input
        suffix = f" [{default}]" if default not in (None, "") else ""  # show the default
        raw = input(f"{prompt}{suffix}: ").strip()  # read the answer
        if raw == "" and default is not None:  # Enter = keep default
            raw = str(default)  # use the default
        if choices and raw.upper() not in [c.upper() for c in choices]:  # not one of the allowed answers
            print(f"  Please answer one of: {', '.join(choices)}")  # help text
            continue  # ask again
        try:
            return cast(raw)  # convert (int, float, str)
        except ValueError:  # conversion failed
            print("  Invalid value, try again.")  # help text


def ask_yes_no(prompt: str, default: bool) -> bool:
    """Ask a yes / no question."""
    answer = ask(prompt + " (y/n)", "y" if default else "n", choices=["y", "n", "yes", "no"])  # read y/n
    return answer.lower().startswith("y")  # True for y / yes


def list_serial_ports() -> list:
    """Return the COM ports present on this PC as (device, description)."""
    try:
        from serial.tools import list_ports  # pyserial port enumeration
        return [(p.device, p.description) for p in list_ports.comports()]  # every port
    except Exception:  # pyserial missing
        return []  # nothing to show


def normalise_port(answer: str, ports: list) -> str:
    """Turn a list number ('2'), a bare COM number ('5' -> 'COM5') or a name into a port name."""
    answer = answer.strip()  # remove spaces
    if answer.isdigit():  # a number
        n = int(answer)  # value
        if 1 <= n <= len(ports):  # a number from the printed list
            return ports[n - 1][0]  # the listed device
        return f"COM{n}"  # otherwise a bare COM number
    if answer.lower().startswith("com"):  # Windows name in any case
        return "COM" + answer[3:]  # canonical upper case
    return answer  # Linux / macOS device path


def ask_module_and_sleep(cfg: OptimPyConfig, ports: list) -> None:
    """Module choice, which also fixes the sleep control: MQ771 = DTR pin, LE270 = ATS24 idle timer."""
    print("  Module:  1) MQ771   2) LE270")  # both supported modules
    answer = ask("  Module (1 or 2)", None, choices=["1", "2"] + list(SUPPORTED_MODULES)).upper()  # no default: always chosen
    cfg.module = {"1": SUPPORTED_MODULES[0], "2": SUPPORTED_MODULES[1]}.get(answer, answer)  # number -> name
    if cfg.module == "LE270":  # LE270: UART sleeps by itself after an idle time, no DTR wire
        cfg.sleep_control = "ats24"  # AT+GTLPMMODE=0 + ATS24=<s>
        cfg.ats24_idle_s = ask("  LE270 inactivity timer: seconds without UART traffic before the module sleeps (ATS24, 1-60)", cfg.ats24_idle_s, cast=int)  # 2 s default
        cfg.ats24_idle_s = min(60, max(1, cfg.ats24_idle_s))  # LE manual: maximum 60 s
        return  # no DTR question for LE270
    cfg.sleep_control = "dtr"  # MQ771: DTR pin is the only sleep control (no ATS24)
    print("  MQ771 sleeps by the DTR pin. Who drives it? (the PPK2 D0 input can only READ it)")  # explain
    print("   1) DTR line of the AT port USB-UART (ADP / EVB board routes it to MAIN_DTR)")  # backend 1
    print("   2) a separate USB-UART adapter: its DTR or RTS pin wired to MAIN_DTR (1.8 V level)")  # backend 2
    print("   3) manual: I move a jumper / switch when asked")  # backend 3
    current = {"uart_dtr": "1", "aux_serial": "2", "manual": "3"}.get(cfg.dtr_backend, "1")  # default answer
    cfg.dtr_backend = {"1": "uart_dtr", "2": "aux_serial", "3": "manual"}[ask("  DTR driver", current, choices=["1", "2", "3"])]  # backend
    if cfg.dtr_backend == "aux_serial":  # extra adapter: which port and which line
        cfg.dtr_aux_port = normalise_port(ask("  DTR adapter port: number from the list or name (e.g. COM9)", cfg.dtr_aux_port or None), ports)  # adapter port
        cfg.dtr_aux_line = ask("  Adapter output wired to MAIN_DTR", cfg.dtr_aux_line, choices=["dtr", "rts"]).lower()  # DTR or RTS pin


def ask_step0(cfg: OptimPyConfig) -> None:
    """Step 0: choose the module COM port (opened at 115200) and the PPK2 port / voltage."""
    print(ui.section("Step 0 - Ports and power"))  # section title
    ports = list_serial_ports()  # available ports
    print("  COM ports found now:" if ports else "  No COM port found yet (normal if the AT port is the module's own USB port: it appears after power on).")  # header
    for i, (dev, desc) in enumerate(ports, 1):  # print them, numbered
        print(f"   {i}) {dev:<10} {desc}")  # one per line
    print("  Note: OptimPy powers the module through the PPK2 first, then opens this port (waiting up to boot_timeout_s for it).")  # explain the order
    cfg.module_port = normalise_port(ask("Module AT port: number from the list, or name such as COM5 (opened at 115200 baud)", cfg.module_port), ports)  # module COM port
    cfg.ppk2_port = ask("PPK2 port (Enter = auto-detect)", cfg.ppk2_port or "auto")  # PPK2 COM port
    if cfg.ppk2_port.lower() == "auto":  # auto-detect requested
        cfg.ppk2_port = ""  # empty = auto-detect
    ask_module_and_sleep(cfg, ports)  # MQ771 -> DTR driver, LE270 -> ATS24 idle time
    cfg.ppk2_source_mv = ask("PPK2 supply voltage to the module VBAT in mV (800-5000)", cfg.ppk2_source_mv, cast=int)  # VOUT
    if not 800 <= cfg.ppk2_source_mv <= 5000:  # outside the PPK2 source-meter range
        print("  PPK2 range is 800-5000 mV, using 3800 mV")  # warn
        cfg.ppk2_source_mv = 3800  # safe default


def _ask_nibble(prompt: str, default: str) -> str:
    """Ask for a 4-bit string such as 0101."""
    while True:  # repeat on invalid input
        value = ask(prompt, default)  # read the answer
        if len(value) == 4 and set(value) <= {"0", "1"}:  # exactly four binary digits
            return value  # valid
        print("  Enter 4 binary digits, e.g. 0101")  # help text


def ask_step1(cfg: OptimPyConfig) -> None:
    """Step 1: questions 1 to 5 plus the UDP server needed by every use case."""
    print(ui.section("Step 1 - Configuration (asked once)"))  # section title
    print(f"1. Module: {cfg.module} (chosen in Step 0)")  # already asked, it decides the sleep control
    cfg.psm_enabled = ask_yes_no("2. PSM required?", cfg.psm_enabled)  # question 2
    if cfg.psm_enabled:  # show / allow editing the timers
        timers = cfg.describe_timers()  # decoded timers
        print(f"   T3412 {timers['T3412 (Periodic-TAU) requested']}, T3324 {timers['T3324 (Active-Time) requested']}")  # show them
        if not ask_yes_no("   Keep these PSM timers?", True):  # user wants other values
            cfg.psm_t3412_bits = ask("   T3412 8-bit string", cfg.psm_t3412_bits)  # periodic TAU
            cfg.psm_t3324_bits = ask("   T3324 8-bit string", cfg.psm_t3324_bits)  # active time
    cfg.edrx_enabled = ask_yes_no("3. eDRX required?", cfg.edrx_enabled)  # question 3
    if cfg.edrx_enabled:  # ask the eDRX timers
        print("   eDRX cycle values: " + ", ".join(f"{k}={v}s" for k, v in EDRX_CYCLE_S.items()))  # help table
        cfg.edrx_catm_cycle = _ask_nibble("   Cat-M eDRX cycle", cfg.edrx_catm_cycle)  # Cat-M cycle
        cfg.edrx_catm_ptw = _ask_nibble("   Cat-M PTW (n+1) x 1.28 s", cfg.edrx_catm_ptw)  # Cat-M PTW
        cfg.edrx_nb_cycle = _ask_nibble("   NB-IoT eDRX cycle", cfg.edrx_nb_cycle)  # NB-IoT cycle
        cfg.edrx_nb_ptw = _ask_nibble("   NB-IoT PTW (n+1) x 2.56 s", cfg.edrx_nb_ptw)  # NB-IoT PTW
    cfg.cycles = ask("4. How many cycles of the use case", cfg.cycles, cast=int)  # question 4
    for key, text in USE_CASES.items():  # list the use cases
        print(f"   {key}  {text}")  # one per line
    cfg.use_case = ask("5. Which use case", cfg.use_case, choices=list(USE_CASES))  # question 5
    if cfg.use_case == "2.5" and not cfg.psm_enabled:  # PSM deep sleep use case without PSM makes no sense
        print(ui.warn("   Use case 2.5 measures PSM deep sleep: PSM is switched on."))  # explain
        cfg.psm_enabled = True  # the common CPSMS setting is then sent with the configured timers
    if cfg.use_case == "2.5":  # PSM deep sleep: 5 minutes by default
        default_sleep = 300.0 if cfg.sleep_wait_s == 240.0 else cfg.sleep_wait_s  # 5 min unless already changed
        cfg.sleep_wait_s = ask("   Deep sleep (PSM) time before DTR wake-up (s)", default_sleep, cast=float)  # 300 s default
    elif cfg.use_case in ("2.2", "2.3", "2.4"):  # sleep use cases
        cfg.sleep_wait_s = ask("   Sleep time before DTR wake-up (s)", cfg.sleep_wait_s, cast=float)  # 240 s default
    else:  # power-off use case
        cfg.off_time_s = ask("   Power-off time between cycles (s)", cfg.off_time_s, cast=float)  # off time
    cfg.rrc_release_s = ask("RAI / fast RRC release after the last packet, seconds (same on every module)", cfg.rrc_release_s, cast=float)  # GTRRCREL in seconds
    cfg.apn = ask('APN for AT+CGDCONT=1,"IP","<apn>" (Enter = empty, network provided)', cfg.apn or "")  # APN
    if cfg.use_case == "2.4":  # MQTT use case: broker settings
        ask_mqtt(cfg)  # broker, credentials, topic, QoS, payload
    elif cfg.use_case == "2.5":  # no data in 2.5
        print("   Use case 2.5 sends no data: no server needed.")  # info
    else:  # UDP use cases
        cfg.udp_server_ip = ask("UDP server IP address", cfg.udp_server_ip)  # UDP server
        while cfg.udp_server_ip in ("", "0.0.0.0") and not cfg.simulate:  # the placeholder cannot receive data
            print("  Enter the real IP address of your UDP server (0.0.0.0 is only a placeholder).")  # help text
            cfg.udp_server_ip = ask("UDP server IP address", "")  # ask again
        cfg.udp_server_port = ask("UDP server port", cfg.udp_server_port, cast=int)  # UDP port
        cfg.udp_payload_text = ask("UDP payload text ({cycle} = cycle number)", cfg.udp_payload_text)  # datagram content
    if cfg.use_case != "2.5":  # 2.5 sends nothing, so nothing comes back
        cfg.downlink_wait_s = ask("Downlink receive window after each uplink, seconds (0 = do not wait for server data)", cfg.downlink_wait_s, cast=float)  # +MIPRUDP / +MQTTMSG window


def ask_mqtt(cfg: OptimPyConfig) -> None:
    """Questions for use case 2.4 (MQTT broker and message)."""
    cfg.mqtt_broker = ask("MQTT broker host name or IP", cfg.mqtt_broker or ("test.broker.example" if cfg.simulate else None))  # broker
    while not cfg.mqtt_broker:  # a broker is mandatory
        cfg.mqtt_broker = ask("MQTT broker host name or IP (required)", None)  # ask again
    cfg.mqtt_port = ask("MQTT broker port (1883 = plain MQTT)", cfg.mqtt_port, cast=int)  # port
    cfg.mqtt_client_id = ask("MQTT ClientID", cfg.mqtt_client_id)  # client id string
    cfg.mqtt_username = ask("MQTT user name (Enter = none)", cfg.mqtt_username or "")  # user
    cfg.mqtt_password = ask("MQTT password (Enter = none)", cfg.mqtt_password or "")  # password (stored in the run config JSON)
    cfg.mqtt_topic = ask("MQTT topic", cfg.mqtt_topic)  # topic
    cfg.mqtt_qos = ask("MQTT QoS", cfg.mqtt_qos, choices=["0", "1", "2"], cast=int)  # QoS
    sub = ask("MQTT downlink topic to subscribe to ({topic} = publish topic, - = none)", cfg.mqtt_sub_topic or "-")  # AT+MQTTSUB topic
    cfg.mqtt_sub_topic = "" if sub.strip() in ("", "-") else sub.strip()  # "" = no subscription
    cfg.mqtt_payload_text = ask("MQTT message text ({cycle} = cycle number)", cfg.mqtt_payload_text)  # message
