"""Objects and helpers shared by the use case files (2.1 to 2.5)."""

from __future__ import annotations  # modern type hints

import threading  # stop event type
import time  # timing
from dataclasses import dataclass, field  # containers

from .. import network  # registration / data call / UDP helpers
from .. import downlink_actions  # user editable reaction to downlink messages


@dataclass
class RunContext:
    """Everything a use case needs, built once by main.py."""

    cfg: object  # OptimPyConfig
    at: object  # ATClient (module UART, 115200)
    ppk: object  # PPK2Controller (power + current measurement)
    dtr: object  # DtrController (module DTR pin)
    stop: threading.Event  # set by Ctrl+C: use cases leave as soon as possible
    settings: list = field(default_factory=list)  # common AT settings (module_config.common_settings), shared by all use cases
    log: callable = print  # console logger
    downlink: object = None  # downlink.DownlinkMonitor (decodes +MIPRUDP / +MQTTMSG / +MQTTBREAK), None = not used


@dataclass
class CycleResult:
    """Outcome of one cycle, consumed by the HTML report."""

    index: int  # cycle number (1..N)
    ok: bool = False  # True when the UDP datagram was sent successfully
    notes: list = field(default_factory=list)  # human readable remarks / failure reasons
    timings: dict = field(default_factory=dict)  # host-side timings in seconds (boot, attach, data call, UDP)
    network: dict = field(default_factory=dict)  # CEREG / CEDRXRDP information read during the cycle
    measurement: object = None  # CycleMeasurement from the PPK2
    downlink: list = field(default_factory=list)  # messages received from the server in this cycle's receive window


def payload_for(cfg, cycle: int) -> bytes:
    """Build the UDP payload for a cycle from the configured text template."""
    return cfg.udp_payload_text.format(cycle=cycle).encode("utf-8")  # e.g. b"OptimPy cycle 3"


def receive_window(ctx: RunContext, result: CycleResult, kinds: tuple, label: str) -> None:
    """Downlink receive window: wait cfg.downlink_wait_s for server data, then let downlink_actions react."""
    cfg, ppk, mon = ctx.cfg, ctx.ppk, ctx.downlink  # short names
    if mon is None or cfg.downlink_wait_s <= 0:  # downlink handling switched off
        return  # socket / connection is closed right away
    ppk.set_phase("rx_wait")  # current while waiting for the server (connected, RRC still active)
    t0 = time.time()  # window start
    ctx.log(f"[RX] waiting up to {cfg.downlink_wait_s:g} s for {label}")  # announce the window
    got = mon.wait_for_message(kinds, since=t0 - 1.0, timeout=cfg.downlink_wait_s, stop=ctx.stop)  # 1 s margin: a very fast answer may beat the window start
    result.timings["rx_wait_s"] = round(time.time() - t0, 2)  # how long the window lasted
    result.downlink.extend(got)  # keep the messages for the report
    if not got:  # nothing came back
        result.notes.append(f"No downlink within {cfg.downlink_wait_s:g} s")  # informational, not a failure
        return  # done
    for msg in got:  # each message received
        result.notes.append(f"Downlink {msg['kind']} from {msg['source']}: {msg['text'][:80]}")  # short note
        try:  # user code must not stop the run
            note = downlink_actions.on_downlink(msg, ctx)  # user reaction (may send AT commands)
        except Exception as exc:  # report the problem
            note = f"on_downlink() error: {exc}"  # visible in the report
        if note:  # the action produced something to report
            result.notes.append(note)  # add it
            ctx.log(f"[RX] {note}")  # and show it


def attach_and_data_call(ctx: RunContext, result: CycleResult) -> bool:
    """Wait for registration and make sure the data call is up. Returns True when an IP address is available."""
    cfg, at, ppk = ctx.cfg, ctx.at, ctx.ppk  # short names
    if ctx.downlink is not None:  # tag every message received from now on with this cycle
        ctx.downlink.cycle = result.index  # cycle number
    ppk.set_phase("attach")  # current from now on is counted as network attach / service request
    t0 = time.time()  # start of the attach phase
    reg = network.wait_registered(at, cfg.attach_timeout_s, cfg.cereg_poll_s)  # poll AT+CEREG? until stat 1 or 5
    result.timings["attach_s"] = round(time.time() - t0, 2)  # host-side attach time
    if reg is None:  # not registered
        result.notes.append(f"Not registered after {cfg.attach_timeout_s:.0f} s")  # failure reason
        return False  # nothing more possible this cycle
    result.network.update({k: v for k, v in reg.items() if k != "stat"})  # keep TAC, cell, RAT, granted timers
    ppk.set_phase("data_call")  # PDP / internal data call activation
    t0 = time.time()  # start time
    call = network.ensure_data_call(at, cfg.data_call_timeout_s, log=ctx.log)  # AT+CGDCONT? / AT+MIPCALL? / AT+MIPCALL=1,<cid>
    result.timings["data_call_s"] = round(time.time() - t0, 2)  # duration
    result.network["cid"] = call["cid"]  # PDP context id used (from AT+CGDCONT?)
    if call.get("apn"):  # APN shown by CGDCONT
        result.network["apn"] = call["apn"]  # for the report
    if not call["ip"]:  # no IP address
        result.notes.append(f"AT+MIPCALL=1,{call['cid']} failed (no IP address)")  # failure reason
        return False  # stop here
    result.network["ip"] = call["ip"]  # local IP for the report
    return True  # ready to send data


def attach_and_send(ctx: RunContext, result: CycleResult, cycle: int) -> None:
    """Use cases 2.1 / 2.2 / 2.3: registration, data call, then one UDP datagram."""
    cfg, at, ppk = ctx.cfg, ctx.at, ctx.ppk  # short names
    if not attach_and_data_call(ctx, result):  # no network / no IP
        return  # failure already noted
    ppk.set_phase("udp_tx")  # UDP transmission
    ppk.mark("UDP send")  # chart marker
    udp = network.udp_send(at, cfg.udp_socket_id, cfg.udp_server_ip, cfg.udp_server_port, payload_for(cfg, cycle), cfg.socket_timeout_s,
                           before_close=lambda: receive_window(ctx, result, ("UDP",), f"a UDP reply from {cfg.udp_server_ip}:{cfg.udp_server_port}"),
                           local_port=cfg.udp_local_port)  # send one datagram, then receive window
    result.timings["udp_s"] = udp.get("duration_s", 0)  # duration
    result.ok = udp["ok"]  # cycle success = datagram accepted by the module stack
    if not udp["ok"]:  # failure
        result.notes.append(f"UDP failed at {udp['step']}")  # failure reason
    else:  # success
        result.notes.append(f"UDP {udp['bytes']} bytes sent to {cfg.udp_server_ip}:{cfg.udp_server_port}")  # info


def attach_and_publish(ctx: RunContext, result: CycleResult, cycle: int) -> None:
    """Use case 2.4: registration, data call, then MQTT connect + publish + close."""
    cfg, at, ppk = ctx.cfg, ctx.at, ctx.ppk  # short names
    if not attach_and_data_call(ctx, result):  # no network / no IP
        return  # failure already noted
    ppk.set_phase("mqtt_tx")  # MQTT connect, publish and close
    ppk.mark("MQTT publish")  # chart marker
    t_mqtt = time.time()  # start of the MQTT transaction (for +MQTTBREAK lookup)
    message = cfg.mqtt_payload_text.format(cycle=cycle)  # message text for this cycle
    window = lambda: receive_window(ctx, result, ("MQTT",), f"an MQTT message on {cfg.sub_topic()}")  # noqa: E731 - downlink window
    mq = network.mqtt_publish(at, cfg, message, before_close=window if cfg.sub_topic() else None)  # whole MQTT transaction
    result.timings["udp_s"] = mq.get("duration_s", 0)  # shown in the "data" column of the report
    result.timings["mqtt_connect_s"] = mq.get("connect_s")  # TCP + CONNECT / CONNACK time
    if mq.get("sub_step"):  # subscription refused: uplink still measured, downlink not possible
        result.notes.append(f"MQTT subscribe failed at {mq['sub_step']}")  # reason
    if ctx.downlink is not None:  # connection lost during the transaction?
        for event in ctx.downlink.events_since(t_mqtt):  # +MQTTBREAK etc.
            if event["kind"] == "MQTTBREAK":  # broker connection broken
                result.notes.append(event["text"])  # show it in the report
    result.ok = mq["ok"]  # cycle success = +MQTTPUB: <n>,1
    if not mq["ok"]:  # failure
        result.notes.append(f"MQTT failed at {mq['step']}")  # failure reason
    else:  # success
        result.notes.append(f"MQTT {mq['bytes']} bytes published to {cfg.mqtt_broker}:{cfg.mqtt_port} topic {cfg.mqtt_topic} QoS {cfg.mqtt_qos}")  # info


def interruptible_wait(ctx: RunContext, seconds: float, label: str) -> bool:
    """Wait `seconds`, printing a countdown every 30 s. Returns False if Ctrl+C stopped the run."""
    ctx.log(f"[WAIT] {label}: {seconds:.0f} s")  # announce the wait
    end = time.time() + seconds  # absolute end time
    while time.time() < end:  # until the end time
        remaining = end - time.time()  # time left
        if ctx.stop.wait(timeout=min(30.0, max(0.0, remaining))):  # sleep in slices of max 30 s, wake on stop
            return False  # stop requested
        if end - time.time() > 1:  # still waiting
            ctx.log(f"[WAIT] {label}: {end - time.time():.0f} s left")  # progress
    return True  # full wait completed
