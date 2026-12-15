"""Network helpers shared by all use cases: registration, data call and UDP transfer.

AT sequence used (Fibocom MTC TCP/UDP application guide V1.4 + TCP/UDP AT manual V2.0):
    AT+CEREG?                         -> wait for <stat> 1 (home) or 5 (roaming)
    AT+CGDCONT?                       -> list the PDP contexts: +CGDCONT: <cid>,"<type>","<APN>","<IP>",...
                                         take the context id (cid) that has an IP allocated (else the first one)
    AT+MIPCALL?                       -> is the internal data call already up? "+MIPCALL: 1,<ip>" = yes, reuse it
    AT+MIPCALL=1,<cid>                -> OK, then async URC "+MIPCALL: <local IP>"  (data call on that context)
    (Step 1: AT+GTSET="IPRFMT",1      -> data received as plain text)
    AT+MIPOPEN=<id>,,"<ip>",<port>,1  -> OK, then URC "+MIPOPEN: <id>,1"  (1 = UDP; local port empty unless udp_local_port)
    AT+MIPSEND=<id>,<len>             -> ">" prompt, then exactly <len> bytes of text (no CR)
                                      -> "+MIPPUSH: <id>,0" / "+MIPSEND: <id>,0,<free>" / OK  (0 = datagram sent)
    [receive window, cfg.downlink_wait_s] -> "+MIPRUDP: <ip>,<port>,<id>,<left>,<text>" if the server answers
    AT+MIPCLOSE=<id>                  -> OK, then "+MIPCLOSE: <id>,0"
MQTT (Fibocom MTC MQTT application guide V1.3 section 3.1 + MQTT AT manual V1.5):
    AT+MQTTUSER=<n>,"<user>","<password>","<ClientID>"   -> OK         (credentials, before every open)
    AT+MQTTOPEN=<n>,"<broker>",<port>,<clean>,<keepalive> -> OK, then URC "+MQTTOPEN: <n>,1"  (1 = connected)
    AT+MQTTSUB=<n>,"<sub topic>",<qos>                    -> OK, then URC "+MQTTSUB: <n>,1"   (1 = subscribed, downlink)
    AT+MQTTPUB=<n>,"<topic>",<qos>,<retain>,"<message>"   -> OK, then URC "+MQTTPUB: <n>,1"   (1 = published)
    [receive window, cfg.downlink_wait_s]                 -> "+MQTTMSG: <n>,<qos>,"<topic>","<payload>"" if the broker sends one
    AT+MQTTCLOSE=<n>                                      -> OK, then URC "+MQTTCLOSE: <n>,1" (1 = closed)
Note: for MQ771 AT+MIPCALL only supports <operation>[,<cid>] - the APN comes from AT+CGDCONT.
"""

from __future__ import annotations  # modern type hints

import re  # parsing of +CEREG answers
import time  # timeouts

from .settings import decode_gprs_timer, human_time, T3324_UNITS_S, T3412_UNITS_S  # timer decoding


def parse_cereg(line: str) -> dict:
    """Parse a +CEREG line (read answer or URC, CEREG mode 4) into a dict."""
    body = line.split(":", 1)[1].strip()  # text after "+CEREG:"
    parts = [p.strip().strip('"') for p in body.split(",")]  # comma separated fields without quotes
    info = {}  # result
    # The read answer starts with <n>; the URC does not. A read answer has <n> then <stat>.
    # We recognise the read answer by the 2nd field being a 1-digit stat while the 3rd is a quoted TAC.
    if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit() and len(parts[1]) == 1:  # "n,stat,..." form
        parts = parts[1:]  # drop <n>
    info["stat"] = int(parts[0]) if parts and parts[0].isdigit() else -1  # registration status
    if len(parts) > 1:  # tracking area code present
        info["tac"] = parts[1]  # TAC (hex string)
    if len(parts) > 2:  # cell id present
        info["ci"] = parts[2]  # cell id (hex string)
    if len(parts) > 3 and parts[3].isdigit():  # access technology present
        info["act"] = {7: "Cat-M (E-UTRAN)", 9: "NB-IoT (E-UTRAN NB-S1)"}.get(int(parts[3]), parts[3])  # 27.007 <AcT>
    bits = [p for p in parts[4:] if re.fullmatch(r"[01]{8}", p)]  # the last 8-bit strings are Active-Time and Periodic-TAU
    if len(bits) >= 2:  # both timers present (network granted values)
        info["active_time"] = f'"{bits[-2]}" = {human_time(decode_gprs_timer(bits[-2], T3324_UNITS_S))}'  # T3324 granted
        info["periodic_tau"] = f'"{bits[-1]}" = {human_time(decode_gprs_timer(bits[-1], T3412_UNITS_S))}'  # T3412 granted
    return info  # parsed fields


def wait_registered(at, timeout_s: float, poll_s: float = 2.0) -> dict | None:
    """Poll AT+CEREG? every poll_s seconds until stat is 1 or 5. Return the parsed info or None on timeout."""
    deadline = time.time() + timeout_s  # absolute timeout
    while time.time() < deadline:  # keep polling
        resp = at.send("AT+CEREG?", timeout=3)  # read registration status
        line = resp.first("+CEREG:")  # the answer line
        if line:  # got an answer
            info = parse_cereg(line)  # decode it
            if info.get("stat") in (1, 5):  # 1 = registered home, 5 = registered roaming
                return info  # done
        time.sleep(poll_s)  # wait before the next poll
    return None  # never registered


def read_pdp_contexts(at) -> list[dict]:
    """AT+CGDCONT? -> list of {"cid", "type", "apn", "ip"} (one per +CGDCONT line)."""
    resp = at.send("AT+CGDCONT?", timeout=3)  # read the defined PDP contexts
    contexts = []  # result
    for line in resp.lines:  # every answer line
        m = re.match(r'^\+CGDCONT:\s*(\d+)\s*,\s*"([^"]*)"\s*,\s*"([^"]*)"(?:\s*,\s*"([^"]*)")?', line)  # cid,"type","apn"[,"addr"]
        if m:  # a context line
            contexts.append({"cid": int(m.group(1)), "type": m.group(2), "apn": m.group(3), "ip": m.group(4) or ""})  # keep it
    return contexts  # may be empty


def pick_context(contexts: list[dict]) -> dict | None:
    """The context to use: the first one with an IP allocated, else the first defined one."""
    for ctx in contexts:  # in cid order (module order)
        if ctx["ip"] and ctx["ip"] not in ("0.0.0.0", "0", "::"):  # IP allocated by the network
            return ctx  # use it
    return contexts[0] if contexts else None  # no IP yet: first defined context


def ensure_data_call(at, timeout_s: float = 60, log=None) -> dict:
    """AT+CGDCONT? (IP / context id), then AT+MIPCALL? / AT+MIPCALL=1,<cid>.

    Returns {"ip": <local ip or None>, "cid": <context id>, "apn": <apn>, "pdp_ip": <IP shown by CGDCONT>}.
    """
    contexts = read_pdp_contexts(at)  # step 1: which context, which IP
    chosen = pick_context(contexts)  # context to dial on
    cid = chosen["cid"] if chosen else 1  # module default context 1 if CGDCONT? gave nothing
    info = {"ip": None, "cid": cid, "apn": chosen["apn"] if chosen else "", "pdp_ip": chosen["ip"] if chosen else ""}  # result
    if log:  # tell the user what was found
        log(f"[PDP] CGDCONT: cid {cid}, APN \"{info['apn']}\", IP {info['pdp_ip'] or 'not allocated yet'}")  # one line
    resp = at.send("AT+MIPCALL?", timeout=3)  # step 2: query the call state: +MIPCALL: <status>[,<ip>]
    line = resp.first("+MIPCALL:")  # answer line
    if line:  # got one
        fields = [f.strip().strip('"') for f in line.split(":", 1)[1].split(",")]  # split the fields
        if fields and fields[0] == "1" and len(fields) > 1:  # status 1 = connected, IP present
            info["ip"] = fields[1]  # already connected: reuse the IP
            return info  # done
    start = time.time()  # reference time for the URC search
    resp = at.send(f"AT+MIPCALL=1,{cid}", timeout=10)  # step 3: data call on the context id read from CGDCONT
    if not resp.ok:  # command refused
        return info  # caller reports the failure
    match = at.wait_for(r"^\+MIPCALL:\s*([0-9a-fA-F\.:]+)", timeout=timeout_s, since=start)  # async URC with the IP
    if match and match.group(1) != "0":  # "+MIPCALL: 0" = activation failed
        info["ip"] = match.group(1)  # local IP address
    return info  # outcome


def udp_send(at, socket_id: int, server_ip: str, server_port: int, payload: bytes, timeout_s: float = 15, before_close=None,
             local_port: int = 0) -> dict:
    """Open a UDP socket, send one datagram, close the socket. Returns a dict with timings / result.

    before_close: optional callable run after a successful MIPPUSH while the socket is still open
    (the downlink receive window: a server reply is only delivered while the socket is open).
    local_port: module source port (guide 3.4.2 example uses 5001); 0 = leave empty, the module picks one.
    """
    result = {"ok": False, "bytes": len(payload), "step": ""}  # result container
    t0 = time.time()  # start time
    start = time.time()  # reference for the URC search
    src = str(local_port) if local_port else ""  # source port field
    resp = at.send(f'AT+MIPOPEN={socket_id},{src},"{server_ip}",{server_port},1', timeout=5)  # protocol 1 = IPv4 UDP
    if not resp.ok:  # refused (e.g. socket already open)
        result["step"] = f"MIPOPEN {resp.final}"  # remember where it failed
        return result  # stop here
    if not at.wait_for(rf"^\+MIPOPEN:\s*{socket_id},1", timeout=timeout_s, since=start):  # wait for "socket active"
        result["step"] = "MIPOPEN no +MIPOPEN: <id>,1"  # failure reason
        at.send(f"AT+MIPCLOSE={socket_id}", timeout=5, quiet_error=True)  # clean up anyway
        return result  # stop here
    resp = at.send_data(f"AT+MIPSEND={socket_id},{len(payload)}", payload, timeout=10)  # '>' prompt, then exactly <len> bytes
    push = next((l for l in resp.lines if l.startswith("+MIPPUSH:")), None)  # "+MIPPUSH: <id>,0" = datagram sent
    if push is None and resp.ok:  # the push status can come just after OK
        m = at.wait_for(rf"^\+MIPPUSH:\s*{socket_id},\s*(\d+)", timeout=5, since=start)  # wait a little for it
        push = m.group(0) if m else None  # line found
    status = push.split(":")[1].split(",")[1].strip() if push and "," in push else ""  # <status>, 0 = success
    result["ok"] = bool(resp.ok and status == "0")  # sent
    result["step"] = "sent" if result["ok"] else f"MIPSEND {resp.final} {push or 'no +MIPPUSH'}"  # outcome
    result["sent_s"] = round(time.time() - t0, 3)  # time until the datagram was handed to the stack
    if result["ok"] and before_close is not None:  # downlink receive window
        before_close()  # socket still open: +MIPRUDP can arrive
    at.send(f"AT+MIPCLOSE={socket_id}", timeout=5, quiet_error=True)  # close the socket (frees it for the next cycle)
    result["duration_s"] = round(time.time() - t0, 3)  # host-side duration of the transfer
    return result  # outcome


def mqtt_publish(at, cfg, message: str, before_close=None) -> dict:
    """Connect to the MQTT broker, subscribe (downlink), publish one message, close. Returns timings / result.

    before_close: optional callable run after the publish while the client is still connected and
    subscribed (the downlink receive window for +MQTTMSG).
    """
    n = cfg.mqtt_client_index  # Fibocom connection number (1..6)
    result = {"ok": False, "bytes": len(message.encode("utf-8")), "step": ""}  # result container
    t0 = time.time()  # start time
    safe = message.replace('"', "'")  # a double quote would end the AT string parameter
    resp = at.send(f'AT+MQTTUSER={n},"{cfg.mqtt_username}","{cfg.mqtt_password}","{cfg.mqtt_client_id}"', timeout=5)  # credentials + ClientID
    if not resp.ok:  # refused
        result["step"] = f"MQTTUSER {resp.final}"  # failure reason
        return result  # stop here
    start = time.time()  # reference for the URC search
    resp = at.send(f'AT+MQTTOPEN={n},"{cfg.mqtt_broker}",{cfg.mqtt_port},{cfg.mqtt_clean_session},{cfg.mqtt_keepalive_s}', timeout=5)  # TCP + MQTT CONNECT
    match = at.wait_for(rf"^\+MQTTOPEN:\s*{n},(\d)", timeout=cfg.mqtt_timeout_s, since=start) if resp.ok else None  # wait for the CONNACK result
    result["connect_s"] = round(time.time() - start, 3)  # connection time (TCP handshake + CONNECT/CONNACK)
    if not match or match.group(1) != "1":  # not connected
        result["step"] = f"MQTTOPEN {resp.final} {match.group(0) if match else 'no +MQTTOPEN'}"  # failure reason
        at.send(f"AT+MQTTCLOSE={n}", timeout=5, quiet_error=True)  # clean up anyway
        return result  # stop here
    if cfg.sub_topic():  # downlink topic configured: subscribe BEFORE publishing so an immediate answer is not missed
        start = time.time()  # reference for the URC search
        resp = at.send(f'AT+MQTTSUB={n},"{cfg.sub_topic()}",{cfg.mqtt_sub_qos}', timeout=5)  # SUBSCRIBE
        match = at.wait_for(rf"^\+MQTTSUB:\s*{n},(\d)", timeout=cfg.mqtt_timeout_s, since=start) if resp.ok else None  # SUBACK result
        result["subscribe_s"] = round(time.time() - start, 3)  # subscribe time
        result["subscribed"] = bool(match and match.group(1) == "1")  # 1 = subscribed
        if not result["subscribed"]:  # not fatal: the uplink is still measured
            result["sub_step"] = f"MQTTSUB {resp.final} {match.group(0) if match else 'no +MQTTSUB'}"  # reason
    start = time.time()  # reference for the URC search
    resp = at.send(f'AT+MQTTPUB={n},"{cfg.mqtt_topic}",{cfg.mqtt_qos},{cfg.mqtt_retain},"{safe}"', timeout=5)  # PUBLISH
    match = at.wait_for(rf"^\+MQTTPUB:\s*{n},(\d)", timeout=cfg.mqtt_timeout_s, since=start) if resp.ok else None  # publish result (QoS 1: after PUBACK)
    result["publish_s"] = round(time.time() - start, 3)  # publish time
    result["ok"] = bool(match and match.group(1) == "1")  # 1 = published successfully
    result["step"] = "published" if result["ok"] else f"MQTTPUB {resp.final} {match.group(0) if match else 'no +MQTTPUB'}"  # outcome
    if before_close is not None and (result["ok"] or result.get("subscribed")):  # downlink receive window
        before_close()  # still connected: +MQTTMSG can arrive
    start = time.time()  # reference for the URC search
    at.send(f"AT+MQTTCLOSE={n}", timeout=5, quiet_error=True)  # DISCONNECT + TCP close
    at.wait_for(rf"^\+MQTTCLOSE:\s*{n},", timeout=10, since=start)  # wait for the close result (not critical)
    result["duration_s"] = round(time.time() - t0, 3)  # whole MQTT transaction
    return result  # outcome
