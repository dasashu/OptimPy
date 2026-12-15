"""Built-in simulator: a fake Fibocom module on a fake serial port + a fake PPK2 current source.

Used by `python main.py --simulate` to demo the application, train a colleague or test changes
without hardware. Currents are rough, typical Cat-M values meant to make the report look
realistic. THEY ARE NOT MEASUREMENTS; every report made in simulation says "SIMULATED".
"""

from __future__ import annotations  # modern type hints

import random  # noise on simulated currents
import re  # command parsing
import threading  # lock
import time  # timing


class SimWorld:
    """State shared by the fake module (UART side) and the fake PPK2 (current side)."""

    def __init__(self):
        self.lock = threading.RLock()  # protects the state
        self.powered = False  # PPK2 DUT power
        self.t_power = 0.0  # time of the last power on
        self.cfun = 1  # module functionality level (CFUN default after boot = 1)
        self.registered_at = None  # time when registration completes (None = not attaching)
        self.ip = None  # data call IP address
        self.apn = ""  # APN of PDP context 1 (AT+CGDCONT)
        self.last_activity = 0.0  # last RRC activity (command needing the network / data)
        self.tx_until = 0.0  # end of the current transmit burst
        self.idle_since = 0.0  # time when RRC was released
        self.dtr_pin_high = True  # module DTR pin level
        self.psm = False  # CPSMS mode (stored in NV, survives power off)
        self.psm_bits = ("00000011", "01011111")  # (T3324, T3412) granted by the simulated network = the requested values
        self.edrx = False  # CEDRXS mode (stored in NV, survives power off)
        self.t3324_s = 6.0  # active time for the simulation
        self.edrx_cycle_s = 81.92  # eDRX cycle (Cat-M default from the configuration)
        self.ptw_s = 2.56  # paging time window
        self.rrc_release_s = 2.0  # real RRC release delay (set from cfg.rrc_release_s by main.py)
        self.lpm_main = 0  # AT+GTLPMMODE main mode: 0 = no pin control (ATS24 timer), 2 = DTR pin
        self.ats24_s = 0  # ATS24 idle time (0 = never sleeps; lost at power off)
        self.last_uart = 0.0  # last UART traffic (host command or module output)

    def set_power(self, on: bool) -> None:
        """Called by the fake PPK2 when VOUT is switched."""
        with self.lock:  # protect the state
            self.powered = on  # new power state
            self.t_power = time.time()  # reference for the boot time
            self.cfun = 1  # module boots with CFUN=1
            self.registered_at = self.t_power + 6.0 if on else None  # auto attach about 6 s after power on
            self.ip = None  # data call lost
            self.last_activity = self.t_power  # radio busy during boot / attach
            self.ats24_s = 0  # ATS24 is not stored at power down (LE manual 5.1)
            self.last_uart = self.t_power  # boot output counts as traffic

    def registered(self) -> bool:
        """True once the simulated attach is complete."""
        return self.registered_at is not None and time.time() >= self.registered_at  # attach finished

    def uart_awake(self, now: float) -> bool:
        """Is the module UART awake? DTR mode: pin HIGH. ATS24 mode: traffic within the last ATS24 seconds."""
        if self.lpm_main == 2:  # DTR controls the UART
            return self.dtr_pin_high  # HIGH = awake
        if self.ats24_s > 0:  # idle timer
            return now - self.last_uart < self.ats24_s  # awake until the timer expires
        return True  # no sleep configured: always awake

    def touch(self) -> None:
        """Mark network activity (keeps RRC connected)."""
        self.last_activity = time.time()  # now

    def current_bin(self, t: float, dt: float):
        """Return (avg uA, peak uA, logic bits) for one 10 ms bin at the present moment."""
        with self.lock:  # consistent view of the state
            now = time.time()  # current time
            bits = 1 if self.dtr_pin_high else 0  # D0 = DTR level
            if not self.powered:  # module unpowered
                return 0.3, 0.5, bits  # PPK2 noise floor
            noise = random.uniform(0.9, 1.1)  # +/-10 % noise
            if now - self.t_power < 2.0:  # boot
                return 35000 * noise, 90000, bits  # boot current
            if self.cfun == 0:  # radio off
                return 4000 * noise, 6000, bits  # CFUN=0 idle
            if now < self.tx_until:  # UDP burst
                return 120000 * noise, 420000, bits  # TX power peaks
            if self.registered_at and now < self.registered_at:  # attaching
                peak = 300000 if random.random() < 0.05 else 90000  # occasional TX peaks
                return 55000 * noise, peak, bits  # attach current
            if now - self.last_activity < self.rrc_release_s + 0.2:  # RRC connected (until fast release)
                if self.idle_since < self.last_activity:  # remember release time
                    self.idle_since = self.last_activity + self.rrc_release_s  # RRC release instant
                return 25000 * noise, 60000, bits  # connected idle
            idle_t = now - self.idle_since  # time in RRC idle
            if self.uart_awake(now):  # UART awake: no deep sleep
                return 6000 * noise, 9000, bits  # light sleep blocked by DTR
            paging = (int(now / 1.28 * 100) % 128) == 0  # one 10 ms paging occasion every 1.28 s
            if self.psm and idle_t > self.t3324_s:  # PSM reached
                return 3.5 * noise, 6, bits  # PSM floor
            if self.edrx and not self.psm:  # eDRX
                in_ptw = (idle_t % self.edrx_cycle_s) < self.ptw_s  # inside the paging time window?
                if in_ptw and paging:  # paging occasion inside PTW
                    return 15000 * noise, 45000, bits  # paging reception
                return (900 if in_ptw else 18) * noise, 1200 if in_ptw else 40, bits  # PTW light sleep / eDRX deep sleep
            if paging:  # normal DRX paging occasion
                return 15000 * noise, 45000, bits  # paging reception
            return 900 * noise, 1200, bits  # DRX light sleep


class FakeModuleSerial:
    """Serial-port look-alike that answers AT commands like a Fibocom MQ771 / LE270."""

    def __init__(self, world: SimWorld, module: str = "MQ771"):
        self.world = world  # shared state
        self.module = module  # module name for AT+CGMR
        self._out = []  # list of (due time, bytes) waiting to be "received" by the host
        self._lock = threading.Lock()  # protects _out
        self._dtr = False  # pyserial dtr attribute (False = de-asserted = pin HIGH)
        self.timeout = 0.05  # same read timeout as the real port
        self._pending_send = None  # (socket id, expected length, bytes so far) after the '>' prompt
        self._udp_dest = {}  # socket id -> (server ip, port) from AT+MIPOPEN
        self._mqtt_sub = {}  # client number -> subscribed topic (downlink)
        self._downlinks = 0  # number of simulated downlink messages sent (alternates the MQTT content)

    # --- pyserial compatible attributes -------------------------------------------------
    @property
    def dtr(self) -> bool:
        """pyserial-like DTR attribute."""
        return self._dtr  # last value

    @dtr.setter
    def dtr(self, value: bool) -> None:
        """Changing DTR changes the simulated module pin (asserted = LOW on a standard USB-UART)."""
        self._dtr = value  # store it
        with self.world.lock:  # update the shared state
            self.world.dtr_pin_high = not value  # standard USB-UART polarity

    @property
    def in_waiting(self) -> int:
        """Number of bytes ready to be read."""
        with self._lock:  # protect the queue
            now = time.time()  # current time
            return sum(len(b) for due, b in self._out if due <= now)  # bytes already due

    def read(self, n: int = 1) -> bytes:
        """Return up to n due bytes (waits up to the timeout if nothing is due)."""
        end = time.time() + self.timeout  # timeout
        while True:  # wait for data
            with self._lock:  # protect the queue
                now = time.time()  # current time
                due = [item for item in self._out if item[0] <= now]  # items ready
                if due:  # something to deliver
                    self._out = [item for item in self._out if item[0] > now]  # keep the rest
                    return b"".join(b for _, b in due)  # deliver all due bytes
            if time.time() >= end:  # timeout
                return b""  # nothing
            time.sleep(0.01)  # small wait

    def close(self) -> None:
        """Nothing to release."""
        pass  # no-op

    # --- module behaviour --------------------------------------------------------------
    def _emit(self, text: str, delay: float = 0.02) -> None:
        """Queue a response line after `delay` seconds."""
        self.world.last_uart = max(self.world.last_uart, time.time() + delay)  # module output keeps the UART awake (ATS24)
        with self._lock:  # protect the queue
            self._out.append((time.time() + delay, f"\r\n{text}\r\n".encode()))  # CR LF framing

    def write(self, data: bytes) -> int:
        """Receive a command from the host and schedule the answer."""
        if self._pending_send is not None:  # bytes after the '>' prompt: the datagram content
            with self.world.lock:  # consistent state
                sid, size, buf = self._pending_send  # current send
                buf += data  # collect
                if len(buf) < size:  # not complete yet
                    self._pending_send = (sid, size, buf)  # wait for more
                    return len(data)  # stored
                self._pending_send = None  # complete
                self._datagram(sid, buf[:size])  # send it
            return len(data)  # bytes "written"
        cmd = data.decode(errors="replace").strip()  # command text
        w = self.world  # short name
        with w.lock:  # consistent state
            booted = w.powered and time.time() - w.t_power > 1.5  # AT interface up after 1.5 s
            if not booted:  # no power or still booting
                return len(data)  # command lost, no answer
            now = time.time()  # current time
            if not w.uart_awake(now):  # UART asleep
                if w.lpm_main == 0 and w.ats24_s > 0:  # ATS24: incoming data wakes the UART, this command is consumed
                    w.last_uart = now  # awake again
                return len(data)  # DTR low: lost; ATS24: used as the wake-up
            w.last_uart = now  # traffic restarts the idle timer
            self._answer(cmd)  # build the answer
        return len(data)  # bytes "written"

    def _datagram(self, sid: str, payload: bytes) -> None:
        """Data after the prompt: datagram sent at once (+MIPPUSH), simulated echo server replies in text."""
        w = self.world  # short name
        w.last_uart = time.time()  # UART traffic
        w.tx_until = time.time() + 0.35  # TX burst
        w.touch()  # radio activity
        self._emit(f"+MIPPUSH: {sid},0")  # 0 = sent
        self._emit(f"+MIPSEND: {sid},0,2048", 0.03)  # free buffer
        self._emit("OK", 0.04)  # final result
        ip, port = self._udp_dest.get(sid, ("0.0.0.0", "0"))  # source of the reply
        reply = "ACK " + payload.decode("utf-8", errors="replace")  # simulated echo server (IPRFMT 1 = plain text)
        self._emit(f"+MIPRUDP: {ip},{port},{sid},0,{reply}", 0.6)  # downlink datagram ~0.6 s later
        w.last_activity = time.time() + 0.6  # radio busy until the reply

    def _answer(self, cmd: str) -> None:
        """Answer one command (caller holds the world lock)."""
        w = self.world  # short name
        up = cmd.upper()  # case-insensitive matching
        if up == "AT+CFUN=0":  # radio off
            w.cfun, w.registered_at, w.ip = 0, None, None  # detached
            self._emit("OK", 0.8)  # detach takes some time
        elif up == "AT+CFUN=1":  # radio on
            w.cfun = 1  # full functionality
            w.registered_at = time.time() + 5.0  # registration in 5 s
            w.touch()  # radio busy
            self._emit("OK", 0.3)  # answer
            self._emit(f'+CEREG: 1,"1A2B","01ABCDEF",7,,,"{w.psm_bits[0]}","{w.psm_bits[1]}"' if w.psm else '+CEREG: 1,"1A2B","01ABCDEF",7', 5.0)  # URC on registration
        elif up.startswith("AT+CPSMS="):  # PSM setting
            w.psm = up.split("=")[1].startswith("1")  # mode 1 = on
            bits = re.findall(r'"([01]{8})"', cmd)  # requested "<T3412>","<T3324>"
            if len(bits) == 2:  # both timers given
                w.psm_bits = (bits[1], bits[0])  # the simulated network grants exactly what was requested
            self._emit("OK")  # accepted
        elif up.startswith("AT+CEDRXS="):  # eDRX setting
            w.edrx = up.split("=")[1].startswith(("1", "2"))  # mode 1/2 = on
            self._emit("OK")  # accepted (4-parameter form accepted by the simulator)
        elif up == "AT+CEREG?":  # registration status
            stat = 1 if w.registered() else 2  # 1 = registered, 2 = searching
            timers = f',,,"{w.psm_bits[0]}","{w.psm_bits[1]}"' if (w.psm and stat == 1) else ""  # granted PSM timers
            self._emit(f'+CEREG: 4,{stat},"1A2B","01ABCDEF",7{timers}')  # answer line
            self._emit("OK", 0.03)  # final result
            if stat == 1:  # registered: a query in PSM / idle triggers a service request in this model
                w.touch()  # radio activity
        elif up == "AT+CGDCONT?":  # PDP contexts: cid 1, IP allocated once registered (default bearer)
            addr = w.ip or ("10.45.0.12" if w.registered() else "0.0.0.0")  # network-assigned address
            self._emit(f'+CGDCONT: 1,"IP","{w.apn}","{addr}",0,0,0,0')  # 27.007 read answer
            self._emit("OK", 0.03)  # final result
        elif up.startswith("AT+CGDCONT="):  # define the context
            m = re.match(r'AT\+CGDCONT=\d+,"[^"]*","([^"]*)"', cmd, re.I)  # APN
            w.apn = m.group(1) if m else ""  # stored
            self._emit("OK")  # accepted
        elif up == "AT+MIPCALL?":  # data call status
            self._emit(f"+MIPCALL: 1,{w.ip}" if w.ip else "+MIPCALL: 0")  # status line
            self._emit("OK", 0.03)  # final result
        elif up.startswith("AT+MIPCALL=1"):  # data call
            self._emit("OK")  # accepted
            w.ip = "10.45.0.12"  # assigned address
            w.touch()  # radio activity
            self._emit(f"+MIPCALL: {w.ip}", 0.6)  # async URC with the IP
        elif up.startswith("AT+MIPOPEN="):  # socket open
            sid = re.match(r"AT\+MIPOPEN=(\d+)", up).group(1)  # socket id
            dest = re.search(r'"([^"]+)",(\d+)', cmd)  # server ip and port
            self._udp_dest[sid] = (dest.group(1), dest.group(2)) if dest else ("0.0.0.0", "0")  # for the reply
            self._emit("OK")  # accepted
            self._emit(f"+MIPOPEN: {sid},1", 0.2)  # socket active
        elif up.startswith("AT+MIPSEND="):  # AT+MIPSEND=<id>,<len>: '>' prompt, then <len> raw bytes
            m = re.match(r"AT\+MIPSEND=(\d+),(\d+)", up)  # socket id, length
            if not m:  # unsupported form
                self._emit("ERROR")  # refused
                return  # done
            self._pending_send = (m.group(1), int(m.group(2)), b"")  # waiting for the data
            with self._lock:  # prompt without CR LF
                self._out.append((time.time() + 0.02, b"\r\n> "))  # data prompt
        elif up.startswith("AT+MIPCLOSE="):  # close socket
            sid = re.match(r"AT\+MIPCLOSE=(\d+)", up).group(1)  # socket id
            self._emit("OK")  # accepted
            self._emit(f"+MIPCLOSE: {sid},0", 0.1)  # closed
        elif up.startswith("AT+MQTTUSER="):  # MQTT credentials
            self._emit("OK")  # accepted
        elif up.startswith("AT+MQTTOPEN="):  # MQTT connect: TCP handshake + CONNECT / CONNACK
            n = re.match(r"AT\+MQTTOPEN=(\d+)", up).group(1)  # client number
            w.tx_until = time.time() + 0.25  # uplink for TCP SYN + CONNECT
            w.touch()  # radio activity
            self._emit("OK")  # accepted
            self._emit(f"+MQTTOPEN: {n},1", 0.9)  # connected after ~0.9 s (round trips to the broker)
            w.last_activity = time.time() + 0.9  # radio busy until CONNACK
        elif up.startswith("AT+MQTTSUB="):  # MQTT subscribe (downlink topic)
            sub = re.match(r'AT\+MQTTSUB=(\d+),"([^"]*)"', cmd, re.I)  # client number + topic (original case)
            n = sub.group(1) if sub else "1"  # client number
            self._mqtt_sub[n] = sub.group(2) if sub else ""  # remember the topic
            w.touch()  # radio activity (SUBSCRIBE / SUBACK)
            self._emit("OK")  # accepted
            self._emit(f"+MQTTSUB: {n},1", 0.3)  # subscribed
            w.last_activity = time.time() + 0.3  # radio busy until SUBACK
        elif up.startswith("AT+MQTTPUB="):  # MQTT publish
            n = re.match(r"AT\+MQTTPUB=(\d+)", up).group(1)  # client number
            w.tx_until = time.time() + 0.3  # uplink PUBLISH
            w.touch()  # radio activity
            self._emit("OK")  # accepted
            self._emit(f"+MQTTPUB: {n},1", 0.4)  # published (QoS 1: after PUBACK)
            w.last_activity = time.time() + 0.4  # radio busy until PUBACK
            if self._mqtt_sub.get(n):  # subscribed: the simulated broker sends a downlink message
                self._downlinks += 1  # count them
                text = "CSQ" if self._downlinks % 2 == 0 else f"hello from broker #{self._downlinks}"  # every 2nd one is a command
                self._emit(f'+MQTTMSG: {n},1,"{self._mqtt_sub[n]}","{text}"', 0.9)  # PUBLISH from the broker
                w.last_activity = time.time() + 0.9  # radio busy until it arrives
        elif up == "AT+CSQ":  # signal quality (used by the downlink "CSQ" action)
            self._emit("+CSQ: 18,99")  # RSSI 18 = -77 dBm
            self._emit("OK", 0.03)  # final result
        elif up.startswith("AT+MQTTCLOSE="):  # MQTT disconnect
            n = re.match(r"AT\+MQTTCLOSE=(\d+)", up).group(1)  # client number
            self._mqtt_sub.pop(n, None)  # subscriptions end with the connection (clean session)
            w.touch()  # radio activity (DISCONNECT + TCP FIN)
            self._emit("OK")  # accepted
            self._emit(f"+MQTTCLOSE: {n},1", 0.3)  # closed
            w.last_activity = time.time() + 0.3  # radio busy until the close completes
        elif up == "AT+CEDRXRDP":  # eDRX dynamic parameters
            self._emit('+CEDRXRDP: 4,"0101","0101","0000"' if w.edrx else "+CEDRXRDP: 0")  # answer
            self._emit("OK", 0.03)  # final result
        elif up == "AT+CGMR":  # firmware revision
            self._emit(f"{self.module}_SIMULATED_FW_1.0")  # fake revision
            self._emit("OK", 0.03)  # final result
        elif up.startswith("AT+GTLPMMODE="):  # sleep control mode
            w.lpm_main = int(up.split("=")[1].split(",")[0] or 0)  # main mode
            self._emit("OK")  # accepted
        elif up.startswith("ATS24="):  # idle timer (only valid with main mode 0)
            if w.lpm_main == 0:  # allowed
                w.ats24_s = int(up.split("=")[1] or 0)  # seconds
                self._emit("OK")  # accepted
            else:  # main mode 1 / 2
                self._emit("ERROR")  # LE manual: ATS24 invalid when main_mode is 1 or 2
        else:  # every other command (AT, CEREG=, CMEE=, GTRRCREL=, queries ...)
            self._emit("OK")  # accepted


class SimPPK2:
    """Fake PPK2 current source driven by SimWorld (used through PPK2Controller(simulator=...))."""

    def __init__(self, world: SimWorld):
        self.world = world  # shared state

    def set_power(self, on: bool) -> None:
        """PPK2 DUT power switch."""
        self.world.set_power(on)  # forward to the world

    def current_bin(self, t: float, dt: float):
        """One simulated bin."""
        return self.world.current_bin(t, dt)  # forward to the world
