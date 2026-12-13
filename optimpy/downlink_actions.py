"""What OptimPy DOES with a message received from the server. Edit this file for your demo.

on_downlink() is called once per received message, in the use case thread, right after the
receive window closes and BEFORE the socket / MQTT connection is closed. It may therefore send
AT commands (ctx.at.send(...)). Every message is already printed, written to the AT log and listed
in the HTML report before this function is called.

Message fields (dict):
    kind    "UDP", "TCP" or "MQTT"
    source  "ip:port" (UDP), "socket n" (TCP) or "topic <name>" (MQTT)
    text    decoded payload text (or "<binary n bytes>")
    hex     payload as hex
    bytes   payload size
    topic / qos (MQTT only), socket (UDP / TCP only)
    raw     the URC line exactly as received

Return a short string to add a note to the cycle in the report, or None.

Built-in commands (a quick way to show the module "acting" on a downlink in a demo):
    "CSQ"   -> the module reads its signal quality (AT+CSQ) and the result is added to the report
    "CEREG" -> the module reads its registration state (AT+CEREG?)
Anything else is just printed and reported.
"""

from __future__ import annotations  # modern type hints

ACTIONS = {  # downlink text (upper case) -> AT command to run
    "CSQ": "AT+CSQ",  # signal quality
    "CEREG": "AT+CEREG?",  # registration state + granted PSM timers
}


def on_downlink(msg: dict, ctx) -> str | None:
    """React to one downlink message. Return a note for the report or None."""
    command = ACTIONS.get(msg["text"].strip().upper())  # is it one of the built-in commands?
    if command is None:  # plain data
        return None  # nothing more to do (already printed and reported)
    resp = ctx.at.send(command, timeout=3, quiet_error=True)  # run the requested command
    answer = next((line for line in resp.lines if line.startswith("+")), resp.final)  # the information line
    return f"Downlink command '{msg['text'].strip()}' -> {command}: {answer}"  # note for the report
