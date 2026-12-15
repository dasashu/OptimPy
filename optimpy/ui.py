"""Console colours in the Fibocom palette (ANSI 24-bit colour codes; plain text when colours are not supported).

Palette (sampled from the Fibocom logo and document cover): logo blue #0098D8, steel blue #81ABC6,
mist #C5D6E2, ink grey #4D4D4D. Set the environment variable NO_COLOR=1 to switch colours off.
"""

from __future__ import annotations  # modern type hints

import os  # environment / Windows console set-up
import sys  # tty detection

FIBO_BLUE = (0, 152, 216)  # #0098D8 - Fibocom logo blue
FIBO_SKY = (127, 211, 247)  # #7FD3F7 - light accent used on dark backgrounds
STEEL = (129, 171, 198)  # #81ABC6 - steel blue band of the Fibocom cover
MIST = (197, 214, 226)  # #C5D6E2 - mist band of the Fibocom cover
GOOD = (10, 163, 106)  # green for OK
BAD = (220, 60, 61)  # red for failures
WARN = (251, 179, 21)  # amber for warnings

ENABLED = sys.stdout.isatty() and not os.environ.get("NO_COLOR")  # colours only on an interactive console
if ENABLED and os.name == "nt":  # Windows 10+ console
    os.system("")  # this empty call switches the Windows console into ANSI (VT100) mode


_PRINT_LOCK = __import__("threading").RLock()  # one line at a time on the console (reader, PPK2 and use case threads print)


def install_safe_print() -> None:
    """Make print() thread safe: each call writes its whole line in one go, so lines never merge."""
    import builtins  # the built-in print
    original = builtins.print  # keep the real one

    def safe_print(*args, sep=" ", end="\n", file=None, flush=False):  # same signature as print()
        text = sep.join(str(a) for a in args) + end  # the complete output of this call
        with _PRINT_LOCK:  # no other thread in between
            original(text, end="", file=file, flush=True)  # one write

    builtins.print = safe_print  # replace it for the whole program


def color(text: str, rgb: tuple, bold: bool = False) -> str:
    """Wrap text in a 24-bit ANSI colour (returns the text unchanged when colours are off)."""
    if not ENABLED:  # no colour support
        return text  # plain text
    r, g, b = rgb  # unpack the colour
    return f"\033[{'1;' if bold else ''}38;2;{r};{g};{b}m{text}\033[0m"  # set colour, text, reset


def banner(version: str) -> str:
    """Start-up banner shown by main.py (ASCII only, so it prints on any Windows console code page)."""
    line = color("=" * 64, FIBO_BLUE)  # horizontal rule in Fibocom blue
    title = color("  Optim", FIBO_BLUE, True) + color("Py", FIBO_SKY, True) + color(f"  v{version}", STEEL)  # OptimPy wordmark
    sub = color("  Cellular IoT power profiling | Fibocom MQ771 / LE270 | Nordic PPK2", MIST)  # subtitle
    return f"\n{line}\n{title}\n{sub}\n{line}"  # whole banner


def section(text: str) -> str:
    """Section title such as '=== Step 1 ==='."""
    return "\n" + color("|| ", FIBO_BLUE, True) + color(text, FIBO_SKY, True)  # blue bar + title


def ok(text: str) -> str:
    """Green text for success."""
    return color(text, GOOD, True)  # green bold


def bad(text: str) -> str:
    """Red text for failures."""
    return color(text, BAD, True)  # red bold


def warn(text: str) -> str:
    """Amber text for warnings."""
    return color(text, WARN, True)  # amber bold


ARROWS = {"TX": ">>", "RX": "<<", "URC": "<*", "INFO": "--", "DL": "##"}  # ASCII markers (safe on every Windows code page)


def console_at(t: float, direction: str, text: str, width: int = 118) -> str:
    """Short console form of an AT log line: 'hh:mm:ss.mmm >> AT+CEREG?' (the file log keeps the full form)."""
    import time as _time  # local import: ui has no other time needs
    stamp = _time.strftime("%H:%M:%S", _time.localtime(t)) + f".{int(t * 1000) % 1000:03d}"  # time of day with ms
    if len(text) > width:  # very long line (hex payloads)
        text = text[: width - 3] + "..."  # cut it on screen only
    return f"  {stamp} {ARROWS.get(direction, '  ')} {text}"  # indented, one marker per direction


def at_line(direction: str, line: str) -> str:
    """Colour an AT log line for the console (TX blue, RX steel, URC sky, INFO amber, DL green)."""
    if direction == "DL":  # decoded downlink message: stands out in green bold
        return color(line, GOOD, True)  # green bold
    rgb = {"TX": FIBO_BLUE, "RX": STEEL, "URC": FIBO_SKY, "INFO": WARN}.get(direction, MIST)  # colour per direction
    return color(line, rgb)  # coloured line
