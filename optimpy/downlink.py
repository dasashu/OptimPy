"""Downlink / unsolicited indication handling: data sent BY the server TO the module.

The Fibocom modules report data received from the network as unsolicited result codes (URCs) on
the AT port. OptimPy registers a handler for each of them in the AT client reader thread, decodes
the message, prints it, writes it to the AT log and marks it on the current trace.

Formats (Fibocom MTC TCP/UDP application guide V1.4 section 2.3.2, MQTT application guide V1.3 section 3):
    +MIPRUDP: <Source_IP>,<Source_Port>,<Socket_ID>,<Left>,<data>       UDP datagram received
              (plain text because Step 1 sends AT+GTSET="IPRFMT",1; example
               "+MIPRUDP: 217.160.51.223,2026,1,0,hello" = "hello" from 217.160.51.223:2026)
    +MIPRTCP: <Socket_ID>,<Left>,<data>                                  TCP data received (same format)
    +MIPSTAT: <Socket_ID>,<status>                                       socket state change (e.g. closed by peer)
    +MQTTMSG: <Client id>,<QoS>,"<topic>","<payload>"                    MQTT message on a subscribed topic
              (the payload can also come on the next line, both forms are handled)
    +MQTTMSGI: ...                                                       buffered-mode notice (AT+MQTTCONF mode 1):
                                                                         recorded; OptimPy uses the default direct mode 0
    +MQTTBREAK: <Client id>,<cause>[,<rc>]                               MQTT connection lost
              cause 1 = server closed / ping timeout, 2 = link down, 3 = not registered

Important for low power use: the module can only receive while it is reachable. A UDP reply is only
delivered while the socket is open, an MQTT message only while the client is connected and
subscribed, and nothing at all reaches a module in PSM. So OptimPy opens a short receive window
(cfg.downlink_wait_s) after each uplink, before closing the socket / MQTT connection.

What to DO with a message: edit on_downlink() in downlink_actions.py. It runs in the use case
thread after the receive window, so it may send AT commands.
"""

from __future__ import annotations  # modern type hints

import re  # URC parsing
import threading  # lock + condition shared with the reader thread
import time  # timestamps and timeouts

HEX_RE = re.compile(r"^(?:[0-9A-Fa-f]{2})+$")  # an even number of hex digits
QUOTES = "\"'“”"  # straight and curly quotes (the Fibocom guide examples use curly quotes)


def decode_data(data: str, text_mode: bool = False) -> tuple:
    """Return (text, hex, size) for a received data field.

    text_mode=True: socket data with IPRFMT 1 (taken as is). Otherwise hex is decoded when it looks like hex.
    """
    data = data.strip().strip(QUOTES)  # remove spaces and quotes around the field
    if data and not text_mode and HEX_RE.match(data):  # hex encoded (AT+GTSET="IPRFMT",0)
        raw = bytes.fromhex(data)  # decode to bytes
        text = raw.decode("utf-8", errors="replace")  # best effort text
        printable = sum(ch.isprintable() or ch in "\r\n\t" for ch in text) >= 0.9 * max(1, len(text))  # mostly text?
        return (text if printable else f"<binary {len(raw)} bytes>"), data.upper(), len(raw)  # text or a binary notice
    return data, data.encode("utf-8").hex().upper(), len(data.encode("utf-8"))  # raw data (IPRFMT 1 / 2)


class DownlinkMonitor:
    """Collects every downlink message / indication of the run. Created once by main.py."""

    def __init__(self, at, ppk=None):
        self.at = at  # ATClient: handlers are registered on it, decoded lines are written to its log
        self.ppk = ppk  # PPK2Controller: a marker is added on the current trace for each message
        self.cycle = 0  # current cycle number, set by the use case helpers (base.py)
        self.messages = []  # data messages: dict(t, cycle, kind, source, text, hex, bytes, raw)
        self.events = []  # other indications: dict(t, cycle, kind, text)
        self._cv = threading.Condition()  # wakes wait_for_message() when a message arrives
        self._pending_mqtt = None  # +MQTTMSG header waiting for its payload on the next line
        at.add_urc_handler(r"^\+MIPRUDP:\s*(.*)$", self._on_udp)  # UDP data
        at.add_urc_handler(r"^\+MIPRTCP:\s*(.*)$", self._on_tcp)  # TCP data
        at.add_urc_handler(r"^\+MQTTMSG:\s*(.*)$", self._on_mqtt)  # MQTT publish from the broker
        at.add_urc_handler(r"^\+MQTTMSGI:\s*(.*)$", self._on_event)  # MQTT buffered-mode notice
        at.add_urc_handler(r"^\+MQTTBREAK:\s*(.*)$", self._on_event)  # MQTT connection lost
        at.add_urc_handler(r"^\+MIPSTAT:\s*(.*)$", self._on_event)  # socket state change
        at.add_urc_handler(r"^(?!\+MQTTMSG:)(.+)$", self._on_any_line)  # catches a payload sent on its own line

    # ------------------------------------------------------------------ handlers (reader thread)
    def _store(self, msg: dict) -> None:
        """Keep, print, log and mark one data message."""
        msg["cycle"] = self.cycle  # cycle in which it arrived
        with self._cv:  # protect the list
            self.messages.append(msg)  # keep it for the report
            self._cv.notify_all()  # wake a waiting use case
        self.at.log("DL", f"[DOWNLINK {msg['kind']}] from {msg['source']} ({msg['bytes']} bytes): {msg['text']}")  # console + AT log
        if self.ppk is not None:  # measurement running
            try:  # never let a marker problem stop the reader thread
                self.ppk.mark(f"{msg['kind']} downlink")  # vertical marker on the current trace
            except Exception:  # e.g. no cycle being recorded
                pass  # ignore

    def _on_udp(self, match, line, t) -> None:
        """+MIPRUDP: <Source_IP>,<Source_Port>,<Socket_ID>,<Left>,<data>"""
        parts = match.group(1).split(",", 4)  # the data field may itself contain commas (raw mode)
        if len(parts) < 5:  # unexpected format: keep the raw line
            parts = ["?", "?", "?", "0", match.group(1)]  # still record it
        text, hexdata, size = decode_data(parts[4], text_mode=True)  # decode the payload
        self._store({"t": t, "kind": "UDP", "source": f"{parts[0].strip(QUOTES)}:{parts[1]}", "socket": parts[2],
                     "left": parts[3], "text": text, "hex": hexdata, "bytes": size, "raw": line})  # record it

    def _on_tcp(self, match, line, t) -> None:
        """+MIPRTCP: <Socket_ID>,<Left>,<data>"""
        parts = match.group(1).split(",", 2)  # socket, left, data
        if len(parts) < 3:  # unexpected format
            parts = ["?", "0", match.group(1)]  # still record it
        text, hexdata, size = decode_data(parts[2], text_mode=True)  # decode the payload
        self._store({"t": t, "kind": "TCP", "source": f"socket {parts[0]}", "socket": parts[0], "left": parts[1],
                     "text": text, "hex": hexdata, "bytes": size, "raw": line})  # record it

    def _on_mqtt(self, match, line, t) -> None:
        """+MQTTMSG: <Client id>,<QoS>,"<topic>","<payload>" (payload possibly on the next line)."""
        parts = match.group(1).split(",", 3)  # client, qos, topic, payload (payload may contain commas)
        client = parts[0].strip() if parts else "?"  # connection number
        qos = parts[1].strip() if len(parts) > 1 else "?"  # QoS of the delivery
        topic = parts[2].strip().strip(QUOTES) if len(parts) > 2 else "?"  # topic name
        if len(parts) < 4 or parts[3].strip() == "":  # payload not on this line
            self._pending_mqtt = {"t": t, "client": client, "qos": qos, "topic": topic, "raw": line}  # wait for the next line
            return  # handled by _on_any_line
        self._store_mqtt(t, client, qos, topic, parts[3], line)  # complete message

    def _store_mqtt(self, t, client, qos, topic, payload, raw) -> None:
        """Record an MQTT message (payload is text, sent as is by the module in direct mode)."""
        text = payload.strip().strip(QUOTES)  # remove quotes around the payload
        self._store({"t": t, "kind": "MQTT", "source": f"topic {topic}", "topic": topic, "qos": qos, "client": client,
                     "text": text, "hex": text.encode("utf-8").hex().upper(), "bytes": len(text.encode("utf-8")), "raw": raw})  # record it

    def _on_any_line(self, match, line, t) -> None:
        """Second line of a two-line +MQTTMSG (only used while a header is pending)."""
        pending, self._pending_mqtt = self._pending_mqtt, None  # take the pending header (if any)
        if pending and line not in ("OK", "ERROR"):  # this line is the payload
            self._store_mqtt(pending["t"], pending["client"], pending["qos"], pending["topic"], line, pending["raw"] + " | " + line)  # record it

    def _on_event(self, match, line, t) -> None:
        """+MQTTBREAK / +MQTTMSGI / +MIPSTAT: recorded and shown, no data."""
        event = {"t": t, "cycle": self.cycle, "kind": line.split(":", 1)[0].lstrip("+"), "text": line}  # record
        if event["kind"] == "MQTTBREAK":  # explain the cause
            fields = [f.strip() for f in match.group(1).split(",")]  # client, cause, rc
            cause = {"1": "server closed / ping timeout", "2": "link down", "3": "not registered"}.get(fields[1] if len(fields) > 1 else "", "unknown cause")  # manual table
            event["text"] = f"{line} ({cause})"  # readable text
        with self._cv:  # protect the list
            self.events.append(event)  # keep it for the report
            self._cv.notify_all()  # wake a waiting use case
        self.at.log("DL", f"[INDICATION] {event['text']}")  # console + AT log

    # ------------------------------------------------------------------ use case side
    def wait_for_message(self, kinds: tuple, since: float, timeout: float, stop=None, grace_s: float = 0.5) -> list:
        """Wait up to timeout for a message of one of `kinds` received after `since`.

        Returns every such message received in the window. After the first one arrives OptimPy waits
        grace_s more so a burst (several datagrams / messages) is collected in the same window.
        """
        deadline = time.time() + timeout  # end of the receive window
        while True:  # until a message, the timeout or Ctrl+C
            got = self.since(since, kinds)  # messages already received in the window
            if got:  # at least one
                time.sleep(grace_s)  # short extra time for a burst
                return self.since(since, kinds)  # everything received
            remaining = deadline - time.time()  # time left
            if remaining <= 0 or (stop is not None and stop.is_set()):  # window over or Ctrl+C
                return []  # nothing received
            with self._cv:  # sleep until a new message or 0.5 s
                self._cv.wait(timeout=min(0.5, remaining))  # wake early on arrival

    def since(self, t0: float, kinds: tuple = ("UDP", "TCP", "MQTT")) -> list:
        """Messages of the given kinds received at or after t0."""
        with self._cv:  # protect the list
            return [m for m in self.messages if m["t"] >= t0 and m["kind"] in kinds]  # filtered copy

    def events_since(self, t0: float) -> list:
        """Indications (+MQTTBREAK, +MIPSTAT, ...) received at or after t0."""
        with self._cv:  # protect the list
            return [e for e in self.events if e["t"] >= t0]  # filtered copy
