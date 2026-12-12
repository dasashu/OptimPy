# OptimPy

OptimPy is a Python application for VS Code that measures how much power a Fibocom **MQ771** or **LE270** cellular module draws in real IoT use cases, using a **Nordic Power Profiler Kit II (PPK2)**. At the end of each run it writes an HTML summary you can show to customers.

```
Step 0  ask COM ports -> open module UART @115200 -> PPK2 source meter ON (module powered)
Step 1  ask module / PSM / eDRX / cycles / use case -> send the AT configuration once
Step 2  run the selected use case N times in a worker thread, measuring each cycle on the PPK2
Step 3  write the HTML summary + CSV + full AT log, and open the report in the browser
```

## 1. Hardware set-up

| Connection | Purpose |
|---|---|
| PPK2 USB "DATA/POWER" to PC | PPK2 control and measurement (own COM port) |
| PPK2 **VOUT** to ADP board **VBAT** (remove the ADP VBAT jumper / own supply), **GND** to GND | PPK2 supplies the module and measures its current (source-meter mode) |
| ADP board USB-UART (MAIN_UART) to PC | AT commands at 115200 8N1. The **DTR** line of this port drives the module DTR |
| PPK2 logic input **D0** to the module DTR test point, PPK2 GND to GND | Records the DTR level on the same time base as the current |

> **Note on the PPK2 GPIO:** the PPK2 logic port (D0 to D7) is input only. It cannot drive a pin. That is why OptimPy drives DTR with the DTR line of the module's USB-UART (`pyserial ser.dtr`), which Fibocom ADP/EVB boards route through their level shifter to the module DTR. D0 then records the real pin level, so the report shows that the wake and sleep signals happened when they should. MQ771 MAIN_DTR is a **1.8 V** input, so never drive it with 3.3 V directly. If your board does not route the UART DTR, set `"dtr_backend": "manual"` and OptimPy will ask you to move DTR by hand.

## 2. Install (Windows, VS Code)

```powershell
cd OptimPy
python -m venv .venv
.venv\Scripts\activate
python -m pip install -r requirements.txt
code .
```
Then press **F5** and pick one of the launch configurations:
* *interactive run*: asks every question
* *repeat run from config_example.json*: no questions
* *simulator demo*: no hardware needed. Use it for a dry run, or to show the report format. Simulated reports are marked as simulated.

Close the nRF Connect Power Profiler app first, because only one program can open the PPK2 at a time.

## 3. The questions

**Step 0:** the module COM port (opened at 115200), the PPK2 port (Enter = auto-detect), and the PPK2 output voltage (default 3800 mV, the MQ771 typical VBAT; the PPK2 range is 800 to 5000 mV).

**Step 1:**
1. Module name: MQ771 or LE270
2. PSM required? (shows the decoded timers and lets you change them)
3. eDRX required? (asks the Cat-M and NB-IoT cycle and PTW)
4. Number of cycles
5. Use case 2.1 / 2.2 / 2.3, plus the sleep time (default 240 s) or the off time
6. APN (empty by default) and the UDP server IP and port

The answers are saved to `logs/<run>/config.json`. To repeat the same test with no questions, run `python main.py --config logs/<run>/config.json`.

## 4. AT sequence (Step 1, sent once)

```
AT+CFUN=0
AT+CGDCONT=1,"IP",""
AT+CEREG=4
AT+CMEE=2
AT+GTRRCREL=2                              // RRC fast release (RAI)
AT+CPSMS=1,,,"01011111","00000011"         // only if PSM = yes   (otherwise AT+CPSMS=0)
AT+CEDRXS=1,4,"0101","0000"                // only if eDRX = yes, Cat-M  (otherwise AT+CEDRXS=0)
AT+CEDRXS=1,5,"0111","0011"                // only if eDRX = yes, NB-IoT
AT+GTLPMMODE=2,1                           // DTR low = sleep allowed, DTR high = awake
AT+CFUN=1
```
OptimPy then reads back `AT+CGMR`, `AT+CPSMS?`, `AT+CEDRXS?`, `AT+GTLPMMODE?` and `AT+GTRRCREL?` for the report.

## 5. Use cases (one file each in `optimpy/use_cases/`)

| File | Cycle |
|---|---|
| `uc_2_1_power_off.py` | PPK2 power ON, boot, re-send the volatile settings, attach, `AT+MIPCALL=1`, UDP send, **PPK2 power OFF**, off time |
| `uc_2_2_psm.py` | DTR HIGH + 500 ms, `AT`, registration check, data call, UDP send, **DTR LOW**: RRC release, T3324, PSM. Waits 4 min, then repeats |
| `uc_2_3_edrx.py` | same as 2.2, but the module sleeps in **eDRX**. `AT+CEDRXRDP` is read to show the eDRX values the network granted |

UDP send: `AT+MIPOPEN=1,,"<ip>",<port>,1` (1 = UDP), then `AT+MIPSEND=1,"<hex>"`, then `AT+MIPPUSH=1,"<ip>",<port>`, then `AT+MIPCLOSE=1`. This follows the Fibocom TCP/UDP guide.
DTR wake and sleep follow the Fibocom Sleep and Wakeup guide: GTLPMMODE=2,1, and a 500 ms wait after wake-up.

## 6. Outputs (`logs/<YYYYmmdd_HHMMSS>/`)

| File | Content |
|---|---|
| `report.html` | Summary tiles, battery-life projection by reporting interval, cycle table, energy per phase, current and DTR traces with hover, configuration, AT statistics |
| `at_log.txt` | Every AT command (TX), response (RX) and unsolicited result code (URC), with millisecond timestamps |
| `cycles_summary.csv`, `cycle_<n>_bins.csv` | The numbers behind the report (10 ms bins: average uA, peak uA, logic bits) |
| `config.json` | The settings used for the run, reusable with `--config` |

## 7. Assumptions and points to check (please read)

* **UDP server:** `udp_server_ip` defaults to the placeholder `0.0.0.0` with port 5000. Set your own collector or echo server.
* **DTR polarity:** a USB-UART pulls its TTL DTR pin **low** when DTR is asserted. OptimPy assumes this (`dtr_inverted_by_board: false`). If the D0 trace in the report shows the opposite of what you expect, set it to `true`.
* **T3412 "1 month":** `"01011111"` is unit 10 h x 31 = **310 h, about 12.9 days**, not one month. Unit 10 h can go no higher. For about one month use unit `110` (320 h), for example `"11000010"` = 640 h, about 26.7 days. The 3GPP spec allows unit 110, but the Fibocom guide lists it as LE series only. The default is left as you specified.
* **T3324 "5 s":** the 2 s unit cannot make 5 s exactly. `"00000011"` = **6 s**.
* **Cat-M PTW:** in `AT+CEDRXS=1,4,"0101","0000"`, the PTW nibble `0000` is 1.28 s on Cat-M under 3GPP 24.008. Use `0001` for 2.56 s. NB-IoT `0011` = 10.24 s is correct.
* **4-parameter CEDRXS:** the MQ771 manual and 3GPP define `AT+CEDRXS` with 3 parameters. OptimPy sends the 4-parameter form you asked for. If the module answers ERROR, it retries without the PTW and logs the retry.
* **GTRRCREL unit:** on MQ771, 2 = 1 s (0.5 s unit). On LE270, 2 = 2 s.
* **GTLPMMODE** is sent whether or not PSM/eDRX is on, because DTR is held high during 2.1 so it does no harm there. On LE270, `AT+CSCLK=1` is also sent and an ERROR is accepted.
* **Use case 2.1:** the volatile settings (CEREG, CMEE, GTRRCREL, GTLPMMODE) are re-sent after every power-on. The module is powered off without a detach, as specified.
* **Cycle 1 of 2.2 / 2.3** includes the first network attach, so the headline averages use cycles 2..N.
* The battery-life numbers are **estimates** built from the measured transaction charge and sleep floor. Long intervals are capped at "> 10 years".
* Phase boundaries are set by the PC. They can be 10 to 50 ms late compared with the PPK2 samples because of USB latency. The charge totals are exact.
