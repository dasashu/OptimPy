# OptimPy

OptimPy is a Python application for VS Code that measures how much power a Fibocom **MQ771** or **LE270** cellular module draws in real IoT use cases, using a **Nordic Power Profiler Kit II (PPK2)**. At the end of each run it writes an HTML summary you can show to customers.

```
Step 0  ask COM ports -> open module UART @115200 -> PPK2 source meter ON (module powered)
Step 1  ask module / PSM / eDRX / cycles / use case -> send the AT configuration once
Step 2  run the selected use case N times in a worker thread, measuring each cycle on the PPK2
Step 3  write the HTML summary + CSV + full AT log, and open the report in the browser
```

## Summary

| | |
|---|---|
| **What it does** | Powers a Fibocom MQ771 / LE270 from a Nordic PPK2, runs a chosen IoT traffic pattern N times, measures every microamp, and produces a customer-ready HTML report |
| **Use cases** | 2.1 Power on, UDP, power off · 2.2 Power on, UDP, PSM (4 min), DTR wake · 2.3 Power on, UDP, eDRX (4 min), DTR wake · **2.4 Power on, MQTT connect + publish + close, PSM / eDRX (4 min), DTR wake** · **2.5 Power on with PSM, deep sleep 5 min, DTR wake (no data)** |
| **Configuration** | Asked once (module, PSM, eDRX timers, cycles, use case), then sent to the module once as one AT sequence |
| **Measurement** | PPK2 source meter, 100 kS/s, reduced to 10 ms bins, exact charge (uAh) and energy (mJ) per cycle and per phase, DTR level on PPK2 D0 |
| **Outputs** | Per run, in `OptimPy/logs/UC<usecase>_<datetime>/`: `<name>_at_log.txt` (all modem UART traffic with timestamps), `<name>_report.html`, CSV data, `<name>_config.json` to repeat the run |
| **Defaults** | 115200 baud, 3.8 V, T3412 640 h (~1 month), T3324 6 s, eDRX Cat-M 81.92 s / PTW 2.56 s, NB-IoT 122.88 s / PTW 10.24 s, RAI / RRC release 2 s, sleep 240 s. **One set of settings for all use cases and both modules** (section 4a) |
| **Downlink (server to module)** | After each uplink the UDP socket / MQTT connection stays open for a 5 s receive window. Data from the server (`+MIPRUDP`, `+MQTTMSG`) is decoded, printed in green, logged, marked on the trace, listed in the report, and passed to `downlink_actions.py` so the app can act on it (section 8.3a) |
| **Runs without hardware** | `python main.py --simulate`: built-in module + PPK2 simulator for all four use cases (reports are marked SIMULATED), see section 2a |

## 1. Hardware set-up

| Connection | Purpose |
|---|---|
| PPK2 USB "DATA/POWER" to PC | PPK2 control and measurement (own COM port) |
| PPK2 **VOUT** to ADP board **VBAT** (remove the ADP VBAT jumper / own supply), **GND** to GND | PPK2 supplies the module and measures its current (source-meter mode) |
| ADP board USB-UART (MAIN_UART) to PC | AT commands at 115200 8N1 |
| **Something that DRIVES MAIN_DTR** (see below) | Puts the module to sleep (DTR LOW) and wakes it (DTR HIGH) |
| PPK2 logic input **D0** to the module DTR pin, PPK2 GND to GND | **Reads** the DTR level on the same time base as the current, and lets OptimPy check every change |

> **Important: the PPK2 cannot drive DTR.** The PPK2 logic port D0 to D7 is input only (Nordic PPK2 user guide: "D0-D7 digital input pins"). A wire from D0 to DTR lets OptimPy *see* the pin, not *change* it. MQ771 MAIN_DTR is a 1.8 V input with an internal **pull-down**, so a pin that only goes to D0 stays LOW. With `AT+GTLPMMODE=2,1` that means "sleep": the UART goes idle and AT gets no answer.
>
> For **MQ771**, pick one DTR driver (Step 0 asks; config key `dtr_backend`). LE270 does not need DTR (see below).
> 1. `uart_dtr`: the DTR line of the AT port USB-UART, if your ADP / EVB board routes it (through its level shifter) to MAIN_DTR.
> 2. `aux_serial`: a small separate USB-UART adapter used only as a switch. Wire its **DTR** (or **RTS**) output to MAIN_DTR at **1.8 V** (a 1.8 V FTDI cable, or a 3.3 V adapter through a level shifter or divider), GND to GND. Set `dtr_aux_port` (e.g. `COM9`) and `dtr_aux_line` (`dtr` or `rts`).
> 3. `manual`: OptimPy asks you to move a jumper or switch and press Enter.
>
> Keep D0 on MAIN_DTR in every case. After each DTR change OptimPy reads D0 and warns if the pin did not follow. Before the first cycle it runs a **DTR self-test**: DTR LOW must silence the UART, DTR HIGH must wake it. If that fails, it stops with the reason (exit code 4), because sleep results would be meaningless. Set `"dtr_self_test": false` to skip it.
>
> If a previous run stored `AT+GTLPMMODE=2,1` and DTR is LOW, the module will not answer at all. Drive DTR HIGH first.
>
> **LE270 sleeps without DTR (ATS24).** Choosing LE270 sets `sleep_control` to `ats24` (MQ771 sets `dtr`); in a config file `auto` means the same rule. With ATS24 the common settings send `AT+GTLPMMODE=0` and `ATS24=2` (`ats24_idle_s`, 1 to 60 s): the UART sleeps by itself after 2 s without traffic, so no DTR wire is needed. Before any command sent after 2 s or more of silence, OptimPy sends a wake-up `AT`, waits 500 ms, then sends the real command (Fibocom Sleep and Wakeup guide 3.1.1: the first command only wakes the UART). ATS24 is not kept at power off, so 2.1 re-sends it after every power on. **MQ771 has no ATS24** (Fibocom: "MQ771 series modules do not support ATS24 and CSCLK"), so MQ771 always needs DTR.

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
* *use case 2.5 PSM deep sleep*: runs 2.5 from `config_uc_2_5_psm_sleep.json` (set `module_port` / `ppk2_port` in it first), and *use case 2.5 in the simulator* runs it without hardware
* *simulator demo*: no hardware needed. Use it for a dry run, or to show the report format. Simulated reports are marked as simulated.

Close the nRF Connect Power Profiler app first, because only one program can open the PPK2 at a time.

## 2a. Testing without hardware: the simulator

Yes, OptimPy can run every use case (2.1 to 2.5) without a PPK2 or a module:
```
python main.py --simulate                       # asks the questions, then runs on the simulator
python main.py --simulate --config my.json      # repeat a saved configuration on the simulator
```
or pick **"OptimPy: simulator demo (no hardware)"** in VS Code (F5).

* **Fake downlink.** After `AT+MIPPUSH` it sends back `+MIPRUDP` with "ACK " + your payload. After `AT+MQTTPUB` it sends `+MQTTMSG` on the subscribed topic: "hello from broker #n", and every second time the command `CSQ`, so you can see the action hook run.
* **Fake module.** It answers on a fake serial port like an MQ771 / LE270. This includes every AT command OptimPy sends (CFUN, CEREG, CPSMS, CEDRXS, GTRRCREL, MIPCALL, MIPOPEN, MIPSEND, MIPPUSH, MQTTUSER, MQTTOPEN, MQTTPUB, MQTTCLOSE, ...) and the unsolicited messages (`+CEREG`, `+MIPCALL`, `+MQTTOPEN`, ...). It also stops answering while DTR is low, the way the real module does.
* **Fake PPK2.** It produces a current trace from the fake module's state: boot, attach, connected, transmit bursts, the RRC release tail, idle DRX paging, the eDRX paging window, the PSM floor and power off. It also records DTR on D0.
* **Same code path.** Everything else runs exactly as on the bench: the common settings, the use case threads, the AT log, the run folder and the HTML report. That makes the simulator good for checking a configuration before a customer visit, training a colleague, showing what the report looks like, and testing code changes.
* **Not a measurement.** The currents are typical values chosen to look realistic. They are not measured on your module or network. Every simulated report carries a yellow **SIMULATED RUN** banner, and the simulator does not check the UDP server or MQTT broker settings. Use the PPK2 for numbers you quote to a customer.

## 3. The questions

**Step 0:** the module COM port (pick its number from the printed list, or type `COM5` / `5`; opened at 115200), the PPK2 port (Enter = auto-detect), then the **module** (`1` = MQ771, `2` = LE270, no default), which decides the sleep control:
* **MQ771** sleeps by the DTR pin: OptimPy asks who drives DTR (1 = AT port USB-UART DTR line, 2 = separate USB-UART adapter, 3 = manual).
* **LE270** sleeps by the ATS24 idle timer, no DTR: OptimPy only asks the **inactivity timer** (seconds without UART traffic before the module sleeps, default 2 s, 1 to 60).

Then the PPK2 output voltage (default 3800 mV, the MQ771 typical VBAT; the PPK2 range is 800 to 5000 mV).

**Step 1:**
1. Module: shown as chosen in Step 0
2. PSM required? (shows the decoded timers and lets you change them)
3. eDRX required? (asks the Cat-M and NB-IoT cycle and PTW)
4. Number of cycles
5. Use case 2.1 / 2.2 / 2.3 / 2.4 / 2.5, plus the sleep time (default 240 s, 300 s for 2.5) or the off time
6. For 2.4: MQTT broker, port (1883), ClientID, user name, password, topic, QoS and message text. For 2.1 to 2.3: the UDP settings below
7. RAI / fast RRC release delay in seconds (default 2 s, same on both modules), APN (empty by default), the **UDP server IP** (must be a real address), the **UDP port** (default 2026) and the **UDP payload text** (default `I am OptimPy sending test data`)

The answers are saved to `logs/<run>/config.json`. To repeat the same test with no questions, run `python main.py --config logs/<run>/config.json`.

## 4. AT sequence (Step 1, sent once)

```
AT+CFUN=0
AT+CGDCONT=1,"IP",""
AT+CEREG=4
AT+CMEE=2
AT+GTRRCREL=<n>                            // RAI / fast RRC release 2 s: n = 4 on MQ771, n = 2 on LE270
AT+CPSMS=1,,,"11000010","00000011"         // only if PSM = yes: T3412 640 h (~1 month), T3324 6 s (otherwise AT+CPSMS=0)
                                           // if the module answers ERROR: retried with "01011111" (310 h)
AT+CEDRXS=1,4,"0101","0001"                // only if eDRX = yes, Cat-M  (otherwise AT+CEDRXS=0)
AT+CEDRXS=1,5,"0111","0011"                // only if eDRX = yes, NB-IoT
AT+GTSET="IPRFMT",0                        // received UDP / TCP data reported as +MIPRUDP / +MIPRTCP with hex data
AT+GTLPMMODE=2,1                           // DTR low = sleep allowed, DTR high = awake (MQ771, or LE270 with sleep_control dtr)
                                           // LE270 with ATS24 instead: AT+GTLPMMODE=0 then ATS24=2 (sleep after 2 s idle, no DTR)
AT+CFUN=1
```
OptimPy then reads back every setting (`AT+CGDCONT?`, `AT+CEREG?`, `AT+CMEE?`, `AT+GTRRCREL?`, `AT+CPSMS?`, `AT+CEDRXS?`, `AT+GTLPMMODE?`) and `AT+CGMR` for the report.

## 4a. Common settings: the same for every use case and both modules

All settings live in one place, `optimpy/settings.py` (`OptimPyConfig`). Every module AT setting is built once in `optimpy/module_config.py` (`common_settings(cfg)`). Use cases 2.1 to 2.5 never define or change a setting. They only read the shared configuration, so a value such as the RAI / fast RRC release delay is identical in every use case. To change a setting, change it in the config (Step 1 answer or the JSON file) and it applies everywhere.

**Values are set in real units, the same on both modules.** OptimPy converts them to the encoding each module needs:

| Setting (config field) | Default | MQ771 sends | LE270 sends | Same real value |
|---|---|---|---|---|
| RAI / fast RRC release (`rrc_release_s`) | 2 s | `AT+GTRRCREL=4` (0.5 s steps) | `AT+GTRRCREL=2` (1 s steps) | 2 s on both |
| PSM T3412 / T3324 (`psm_t3412_bits`, `psm_t3324_bits`) | 640 h / 6 s | `AT+CPSMS=1,,,"11000010","00000011"` | same | 3GPP encoding, same meaning on both |
| eDRX cycle / PTW | Cat-M 81.92 s / 2.56 s, NB-IoT 122.88 s / 10.24 s | `AT+CEDRXS=1,4,"0101","0001"`, `AT+CEDRXS=1,5,"0111","0011"` | same | 3GPP encoding |
| Sleep control | MQ771: DTR low = sleep; LE270: sleep after `ats24_idle_s` (2 s) idle | `AT+GTLPMMODE=2,1` | `AT+GTLPMMODE=0` + `ATS24=2` | same |
| CEREG / CMEE / APN | 4 / 2 / empty | same | same | same |
| Timeouts and waits (`wake_settle_s`, `wake_timeout_s`, `cereg_poll_s`, `attach_timeout_s`, `data_call_timeout_s`, `socket_timeout_s`, `sleep_wait_s`, `off_time_s`, `off_record_s`) | 0.5 s, 10 s, 2 s, 180 s, 60 s, 15 s, 240 s, 10 s, 1 s | used as is | used as is | same |
| UDP server, port, payload | 217.160.51.223, 2026, `I am OptimPy sending test data` | same | same | same |

**Where a module can't take a value, OptimPy says so.** It prints a `NOTE` on the console, writes it to the AT log, and lists it in the report's "Common module settings" table. This covers:
* **RAI delay:** a delay that one module can't represent (for example 2.5 s on LE270, or more than 10 s on MQ771) is rounded to the nearest step.
* **T3412:** if MQ771 refuses the 320 h unit, OptimPy falls back to `"01011111"` (310 h). The Fibocom guide lists that unit for LE series only.
* **eDRX PTW:** if a module refuses the 4-parameter `AT+CEDRXS`, OptimPy sends the 3-parameter form.

**Differences that come from the modules themselves, not from OptimPy:**
* Whether a setting survives power off differs: LE270 loses `GTRRCREL` and `GTLPMMODE`. OptimPy re-sends the same values after power-on, so behaviour stays the same.
* `AT+CSCLK=1` is sent only to LE270, because MQ771 does not support it. The LE manual says it has no practical effect, so behaviour stays the same.

**What legitimately differs by use case.** These are part of the use case definition, not settings:
* 2.1 keeps DTR high and powers the module off between cycles (`off_time_s`).
* 2.2 lets the module sleep in PSM and 2.3 in eDRX for `sleep_wait_s`. PSM and eDRX are switched on by the Step 1 answers, which also apply to every use case. If you run 2.2 with PSM off, or 2.3 with eDRX off, OptimPy warns you.
* 2.4 sleeps in whichever mode the common settings enable: PSM if PSM = yes, otherwise eDRX if eDRX = yes, otherwise normal idle DRX (with a warning).
* 2.5 needs PSM. If you pick 2.5 with PSM = no, OptimPy switches PSM on (same common CPSMS timers) and says so. Its sleep time defaults to 300 s (5 min). It sends no data, so no server is asked for.

## 5. Use cases (one file each in `optimpy/use_cases/`)

| File | Cycle |
|---|---|
| `uc_2_1_power_off.py` | PPK2 power ON, boot, re-send the non-persistent common settings (same values), attach, `AT+CGDCONT?` + `AT+MIPCALL=1,<cid>`, UDP send, **PPK2 power OFF**, off time |
| `uc_2_2_psm.py` | DTR HIGH + 500 ms, `AT`, registration check, data call, UDP send, **DTR LOW**: RRC release, T3324, PSM. Waits 4 min, then repeats |
| `uc_2_3_edrx.py` | same as 2.2, but the module sleeps in **eDRX**. `AT+CEDRXRDP` is read to show the eDRX values the network granted |
| `uc_2_4_mqtt.py` | DTR wake, registration check, data call, **MQTT** `AT+MQTTUSER`, `AT+MQTTOPEN`, `AT+MQTTPUB`, `AT+MQTTCLOSE`, then **DTR LOW**: sleeps in PSM or eDRX (from the common settings) for 4 min, then repeats |
| `uc_2_5_psm_sleep.py` | DTR HIGH + 500 ms, `AT`, registration check with `AT+CEREG?` (local, no radio traffic), **DTR LOW**: T3324 then **PSM deep sleep** for 5 min, then repeats. No data: it measures the pure PSM floor and the cost of a DTR wake |

Data call: `AT+CGDCONT?` shows the PDP contexts and the IP allocated; OptimPy takes the context id (cid) that has an IP (else the first one), checks `AT+MIPCALL?` and, if the call is not up, sends `AT+MIPCALL=1,<cid>`.
UDP send: `AT+MIPOPEN=1,5001,"<ip>",<port>,1` (local port 5001, 1 = UDP, as in guide V1.4 section 3.4.2), then `AT+MIPSEND=1,"<hex>"`, then `AT+MIPPUSH=1,"<ip>",<port>`, then `AT+MIPCLOSE=1`. This follows the Fibocom TCP/UDP guide.
MQTT send: `AT+MQTTUSER=1,"<user>","<password>","<ClientID>"`, `AT+MQTTOPEN=1,"<broker>",<port>,<clean>,<keepalive>`, `AT+MQTTPUB=1,"<topic>",<qos>,<retain>,"<message>"`, `AT+MQTTCLOSE=1`. This follows the Fibocom MQTT application guide (section 3.1) and the MQTT AT manual.
DTR wake and sleep follow the Fibocom Sleep and Wakeup guide: GTLPMMODE=2,1, and a 500 ms wait after wake-up.

## 6. Outputs (saved in the project folder: `OptimPy/logs/UC<usecase>_<YYYYmmdd_HHMMSS>/`)

Every run gets its own folder named after the use case and the start date-time, for example `logs/UC2.2_20261212_142335/`. Every file inside starts with the same name, so files stay identifiable even if you copy them elsewhere. The folder is always under the project folder, whichever directory VS Code or the terminal starts from (you can change it with `--logs <folder>`).

| File | Content |
|---|---|
| `UC2.2_20261212_142335_at_log.txt` | **All UART traffic with the modem**: every AT command sent (TX), every response (RX), every unsolicited result code (URC), plus OptimPy notes (DTR changes, timeouts), each line with a millisecond timestamp |
| `UC2.2_20261212_142335_report.html` | Header with the test setup (protocol, server, payload, PSM / eDRX, RAI, APN, sleep / wake, downlink), summary tiles, battery-life projection by reporting interval, cycle table, energy per phase, current and DTR traces with hover, configuration, AT statistics |
| `UC2.2_20261212_142335_cycles_summary.csv`, `..._cycle_<n>_bins.csv` | The numbers behind the report (10 ms bins: average uA, peak uA, logic bits) |
| `UC2.2_20261212_142335_config.json` | The settings used for the run, reusable with `--config` |

The AT log starts the moment the module port opens (Step 0), before the use case is chosen. Until then it is written as `logs/pending_<datetime>_at_log.txt`, and after Step 1 it is moved into the run folder under its final name with nothing lost. If a run is stopped before Step 1 ends, the `pending_` log stays in `logs/`. The `logs/` folder is excluded from git (`.gitignore`), so test data stays on your PC and is not pushed to GitHub.

## 6a. Look and feel (Fibocom colours)

The HTML report and the console use the colour combination of the Fibocom logo and document cover. The colours were sampled from the logo and cover of the Fibocom guides supplied with this project:

| Role | Colour | Used for |
|---|---|---|
| Fibocom logo blue | `#0098D8` | current trace, tile numbers, accents, console banner |
| Line blue | `#0086CD` / deep `#0071B3` | header gradient, links, small text on white (readable contrast) |
| Steel blue | `#81ABC6` | peak band in the charts, header wave, console RX lines |
| Mist | `#C5D6E2` / ice `#EEF5FA` | header wave, table headers, chart phase bands |
| Ink grey | `#4D4D4D` | body text, DTR trace |
| Navy (header background) | `#06233F` | report header gradient (navy to Fibocom blue) |

The report has a navy-to-Fibocom-blue header with the wave shape from the Fibocom document cover, chips for module, use case, low-power mode, supply and port, raised KPI cards (battery life highlighted in blue), card sections, share-of-energy bars, and the current charts in Fibocom blue. It follows the browser's dark mode. The Fibocom logo itself is not embedded, only its colours. The console prints a coloured OptimPy banner, blue step and cycle titles, colour-coded AT traffic (TX blue, RX steel, URC sky blue, INFO amber) and green OK / red FAILED results. Set `NO_COLOR=1` to switch console colours off. The log files stay plain text.

## 7. Assumptions and points to check (please read)

* **UDP server:** `udp_server_ip` defaults to the test server `217.160.51.223`, port `2026`. Change both in Step 1 or the config file to use another server. Step 1 will not accept 0.0.0.0, and a run from a config file with 0.0.0.0 stops with exit code 3.
* **DTR polarity:** a USB-UART pulls its TTL DTR / RTS pin **low** when the line is asserted. OptimPy assumes this (`dtr_inverted_by_board: false`). If OptimPy warns that D0 reads the opposite level, set it to `true`.
* **Console:** the screen shows a short form of the AT traffic (`hh:mm:ss.mmm >> command`, `<< answer`, `<* unsolicited`, `-- info`, `## downlink`); repeated `AT` retries are folded into one line. The AT log file keeps every line in full.
* **T3412 "1 month":** an exact month can't be encoded. OptimPy uses `"11000010"` = unit 320 h x 2 = **640 h, about 26.7 days**, the closest value (the next step is 960 h, 40 days). The Fibocom PSM guide lists unit 320 h as LE series only, so if the module answers ERROR, OptimPy retries with `"01011111"` = 310 h (about 12.9 days, the longest value with the 10 h unit) and logs it. The network may also grant a different value; the report shows the granted T3412 from +CEREG.
* **T3324 "5 s":** the 2 s unit cannot make 5 s exactly. `"00000011"` = **6 s**.
* **Cat-M PTW:** set to `0001` = 2.56 s (3GPP 24.008: Cat-M PTW = (n+1) x 1.28 s). NB-IoT `0011` = 10.24 s.
* **4-parameter CEDRXS:** the MQ771 manual and 3GPP define `AT+CEDRXS` with 3 parameters. OptimPy sends the 4-parameter form you asked for. If the module answers ERROR, it retries without the PTW and logs the retry.
* **GTRRCREL:** you set the delay in seconds (`rrc_release_s`, default 2 s). Your original sequence said `AT+GTRRCREL=2`, which is 1 s on MQ771 but 2 s on LE270. To keep both modules identical, 2 s is sent as `AT+GTRRCREL=4` on MQ771 and `AT+GTRRCREL=2` on LE270.
* **GTLPMMODE** is sent whether or not PSM/eDRX is on, because DTR is held high during 2.1 so it does no harm there. On LE270, `AT+CSCLK=1` is also sent and an ERROR is accepted.
* **Use case 2.1:** the common settings that the module does not keep over power off (CEREG, CMEE, GTRRCREL, plus GTLPMMODE and CSCLK on LE270) are re-sent after every power-on, with exactly the values accepted in Step 1. The module is powered off without a detach, as specified.
* **MQTT broker:** `mqtt_broker` is empty by default. Step 1 requires it, and a run from a config file stops with exit code 3 until it is set. Plain MQTT on port 1883 is used. TLS (port 8883) needs certificates loaded with `AT+GTSSLFILE` and is not part of this version. The password is stored in plain text in the run's config JSON.
* **Cycle 1 of 2.2 / 2.3 / 2.4 / 2.5** includes the first network attach, so the headline averages use cycles 2..N.
* The battery-life numbers are **estimates** built from the measured transaction charge and sleep floor. Long intervals are capped at "> 10 years".
* Phase boundaries are set by the PC. They can be 10 to 50 ms late compared with the PPK2 samples because of USB latency. The charge totals are exact.

## 8. Full algorithm

### 8.1 Program flow (`main.py`)

```
START
 |- parse options (--config, --simulate, --no-browser, --logs)
 |- create <project>/logs/, start the AT log as logs/pending_<datetime>_at_log.txt
 |- STEP 0 (skipped with --config)
 |    list COM ports -> ask module port, PPK2 port (auto), PPK2 voltage (mV)
 |- PPK2: open -> get_modifiers() (calibration) -> use_source_meter() -> set_source_voltage(mV)
 |- PPK2: start_measuring() -> measurement thread starts (8.5)
 |- PPK2: toggle_DUT_power("ON")  -> module powered FIRST
 |- open module UART: 115200 8N1, no flow control, DTR preset HIGH (awake) before the port opens,
 |    retried for up to boot_timeout_s (30 s): a module USB AT port only appears after power on
 |    -> still not openable: clear error (wrong name, port used by another program, ports present), exit code 2
 |    if the port disappears later (2.1 powers the module off), the reader reopens it automatically
 |- DTR HIGH + 500 ms
 |- STEP 1 (questions skipped with --config; module output is logged but not echoed while you answer)
 |- create logs/UC<usecase>_<datetime>/, move the AT log there as UC<usecase>_<datetime>_at_log.txt,
 |    save UC<usecase>_<datetime>_config.json
 |- poll "AT" every 0.5 s until OK (max 30 s)            -> no answer: exit code 2
 |- send the one-time configuration (8.2)
 |- STEP 2: start worker thread "usecase-<id>" running REGISTRY[use_case].run(ctx)
 |    main thread waits; Ctrl+C sets the stop event, and the use case ends after its current step
 |- clean up: stop PPK2 stream, PPK2 DUT power OFF, close UART and AT log
 |- STEP 3: write CSV + report.html (8.6), open it in the browser
END  (exit code 0 = every cycle sent its UDP datagram, 1 = at least one failure)
```

### 8.2 One-time configuration (`module_config.py`)

| # | Command | Why | Condition |
|---|---|---|---|
| 1 | `AT+CFUN=0` | radio off while settings change (15 s timeout) | always |
| 2 | `AT+CGDCONT=1,"IP","<apn>"` | PDP context 1, IPv4, empty APN = network provided | always |
| 3 | `AT+CEREG=4` | registration URC with the granted Active-Time and Periodic-TAU | always |
| 4 | `AT+CMEE=2` | verbose `+CME ERROR` text | always |
| 5 | `AT+GTRRCREL=<n>` | RAI / fast RRC release 2 s after the last packet (MQ771 n=4, LE270 n=2) | always |
| 6 | `AT+CPSMS=1,,,"11000010","00000011"` | PSM: T3412 640 h, T3324 6 s. On ERROR, retried with `"01011111"` (310 h) | PSM = yes |
| 6' | `AT+CPSMS=0` | clear an old PSM setting (stored in NV) | PSM = no |
| 7 | `AT+CEDRXS=1,4,"0101","0001"` | eDRX Cat-M 81.92 s, PTW 2.56 s. On ERROR, retried without the PTW | eDRX = yes |
| 8 | `AT+CEDRXS=1,5,"0111","0011"` | eDRX NB-IoT 122.88 s, PTW 10.24 s. Same retry | eDRX = yes |
| 7' | `AT+CEDRXS=0` | clear an old eDRX setting (stored in NV) | eDRX = no |
| 9 | `AT+GTLPMMODE=2,1` | DTR controls sleep: LOW = sleep allowed, HIGH = awake | always |
| 9b | `AT+CSCLK=1` | sleep enable from the Fibocom sleep guide (ERROR tolerated) | LE270 only |
| 10 | `AT+CFUN=1` | radio on: network attach starts | always |
| 11 | `AT+CGDCONT?`, `AT+CEREG?`, `AT+CMEE?`, `AT+GTRRCREL?`, `AT+CPSMS?`, `AT+CEDRXS?`, `AT+GTLPMMODE?`, `AT+CGMR` | read back for the report | always |

Rows 2 to 9b all come from one function, `module_config.common_settings(cfg)`. After every power-on (use case 2.1) the rows the module does not keep are re-sent with the same accepted command: `AT+CEREG=4`, `AT+CMEE=2`, `AT+GTRRCREL=<n>`, plus `AT+GTLPMMODE=2,1` and `AT+CSCLK=1` on LE270.

### 8.3 Building blocks shared by the use cases (`network.py`, `use_cases/base.py`)

In the code, the registration, data call and UDP steps are one shared function, `attach_and_send()`, so every UDP use case sends data in exactly the same way (2.4 uses `attach_and_publish()` for MQTT, and 2.5 sends no data). Section 8.4 spells them out for each use case.

```
attach_and_send(cycle):
  phase "attach"    : repeat AT+CEREG? every 2 s until <stat> = 1 (home) or 5 (roaming)   [max 180 s]
                      keep TAC, cell, RAT, granted Active-Time / Periodic-TAU for the report
  phase "data_call" : AT+CGDCONT?  -> +CGDCONT: <cid>,"<type>","<APN>","<IP>"  take the cid with an IP (else the first)
                      AT+MIPCALL?  -> "+MIPCALL: 1,<ip>" means already up
                      otherwise AT+MIPCALL=1,<cid> -> OK -> wait for URC "+MIPCALL: <ip>"   [max 60 s]
  phase "udp_tx"    : AT+MIPOPEN=1,5001,"<server>",<port>,1 -> OK -> URC "+MIPOPEN: 1,1"  (5001 = local port, 1 = UDP)
                      AT+MIPSEND=1,"<payload hex>"         -> "+MIPSEND: 1,0,<free>" OK
                      AT+MIPPUSH=1,"<server>",<port>       -> "+MIPPUSH: 1,0" OK         (0 = sent)
  phase "rx_wait"   : socket still open, wait up to downlink_wait_s (5 s) for "+MIPRUDP: ..." (section 8.3a)
                      AT+MIPCLOSE=1                         -> OK, "+MIPCLOSE: 1,0"
                      cycle OK = MIPPUSH status 0
DTR wake          : DTR HIGH -> wait 500 ms -> "AT" must answer OK within 10 s
DTR allow sleep   : DTR LOW
```
Payload: `"I am OptimPy sending test data"` (UTF-8, sent as hex), configurable with `udp_payload_text` (`{cycle}` in the text becomes the cycle number).

### 8.3a Downlink: unsolicited indications from the server (`downlink.py`, `downlink_actions.py`)

The module reports data sent by the server as unsolicited result codes (URCs). OptimPy watches for them during the whole run:

| URC | Meaning | What OptimPy does |
|---|---|---|
| `+MIPRUDP: <ip>,<port>,<socket>,<left>,<hex>` | UDP datagram received | hex decoded to text, printed, logged, reported |
| `+MIPRTCP: <socket>,<left>,<hex>` | TCP data received | same |
| `+MQTTMSG: <n>,<qos>,"<topic>","<payload>"` | MQTT message on a subscribed topic (payload may also come on the next line) | same |
| `+MQTTBREAK: <n>,<cause>` | MQTT connection lost (1 = server / ping, 2 = link down, 3 = not registered) | shown as an indication, added to the cycle notes |
| `+MIPSTAT`, `+MQTTMSGI` | socket state change, buffered-mode notice | shown and reported |

How it works:
1. The AT reader thread matches every received line against the registered URC patterns (`ATClient.add_urc_handler`). A match is decoded at once, printed in green as `[DOWNLINK UDP] from <ip>:<port> (n bytes): <text>`, written to the AT log with direction `DL`, and marked on the current trace.
2. A module can only receive while it is reachable: a UDP reply only while the socket is open, an MQTT message only while the client is connected and subscribed, and nothing in PSM. So after each uplink the use case opens a **receive window** of `downlink_wait_s` (5 s) in phase `rx_wait`, before `AT+MIPCLOSE` / `AT+MQTTCLOSE`. The window ends 0.5 s after the first message arrives, or at the timeout. No message is a note, not a failure. The `rx_wait` phase shows in the energy breakdown what listening for a reply costs.
3. For each message received, `on_downlink(msg, ctx)` in `optimpy/downlink_actions.py` is called. It runs in the use case thread while the connection is still open, so it may send AT commands. Built in: a downlink text `CSQ` makes the module run `AT+CSQ`, and `CEREG` runs `AT+CEREG?`, with the answer added to the report. Edit this file to add your own actions.
4. The report gets a **Downlink messages** table (time, cycle, type, source, size, decoded text, hex), and the cycle notes list each message.

Fibo Test Server: it sends a UDP downlink as the reply to the device's next uplink, which arrives inside the window. For MQTT it publishes an ACK on `<topic>/ack`, which is the default `mqtt_sub_topic`.

### 8.4 Use cases (every AT command of a cycle)

UDP settings used in every cycle (Step 1 questions or the config JSON):

| Setting | Default | Meaning |
|---|---|---|
| `udp_server_ip` | `217.160.51.223` | IP of the UDP test server. A real run refuses to start if it is 0.0.0.0 |
| `udp_server_port` | `2026` | UDP port of the server |
| `udp_payload_text` | `I am OptimPy sending test data` | datagram content (30 bytes). Add `{cycle}` to include the cycle number. It is sent hex-encoded, so "I am OptimPy sending test data" becomes `4920616D204F7074696D50792073656E64696E6720746573742064617461` |
| `udp_socket_id` | `1` | socket number used by MIPOPEN / MIPSEND / MIPPUSH / MIPCLOSE |
| `udp_local_port` | `5001` | module source port in `AT+MIPOPEN` (guide 3.4.2 example). 0 = leave the field empty, the module picks one |
| `downlink_wait_s` | `5` | seconds the socket stays open after MIPPUSH to receive the server reply (`+MIPRUDP`). 0 = close right away |

**2.1 Power on, UDP, power off** (`uc_2_1_power_off.py`)
```
DTR HIGH (kept HIGH for the whole run)
PPK2 power OFF -> wait off_time_s                      (cycle 1 also starts from a cold power-on)
for cycle = 1..N:
        ---- power on ----------------------------------------------------- phase "boot"
        PPK2 toggle_DUT_power("ON")
        AT                           repeated until OK (max 30 s)                         -> boot_s
        AT+CEREG=4, AT+CMEE=2, AT+GTRRCREL=<n> (+ GTLPMMODE, CSCLK on LE270)  same common settings, re-sent
        ---- network registration ------------------------------------- phase "attach"
        AT+CEREG?                    every 2 s until +CEREG: 4,<stat>,...  stat = 1 (home) or 5 (roaming)   [max 180 s]
        ---- data call (context id read from AT+CGDCONT?) -------------- phase "data_call"
        AT+CGDCONT?                  +CGDCONT: <cid>,"IP","<APN>","<IP>"  -> cid with an IP allocated (else first)
        AT+MIPCALL?                  "+MIPCALL: 1,<ip>" = already up -> skip the next line
        AT+MIPCALL=1,<cid>           OK, then wait for URC "+MIPCALL: <local ip>"                          [max 60 s]
        ---- UDP datagram to udp_server_ip:udp_server_port ------------- phase "udp_tx"
        AT+MIPOPEN=1,5001,"<udp_server_ip>",<udp_server_port>,1  OK, then URC "+MIPOPEN: 1,1"  (5001 local port, last 1 = UDP)
        AT+MIPSEND=1,"<payload as hex>"                          "+MIPSEND: 1,0,<free buffer>"  OK
        AT+MIPPUSH=1,"<udp_server_ip>",<udp_server_port>         "+MIPPUSH: 1,0"  OK   <- 0 = datagram sent
        ---- downlink receive window (socket still open) --------------- phase "rx_wait"
        wait up to downlink_wait_s for URC "+MIPRUDP: <ip>,<port>,1,<left>,<hex>" -> decode, print, on_downlink()
        AT+MIPCLOSE=1                                            OK, then URC "+MIPCLOSE: 1,0"
        cycle result = OK only if +MIPPUSH status is 0
        ---- power off ---------------------------------------------------- phase "off"
        PPK2 toggle_DUT_power("OFF") ; record 1 s of the off state ; end of cycle measurement
        wait off_time_s (not after the last cycle)
```

**2.2 Power on, UDP, PSM** (`uc_2_2_psm.py`)
```
for cycle = 1..N:
        ---- wake up ------------------------------------------------------ phase "wake"
        DTR HIGH, wait 500 ms
        AT                           repeated until OK (max 10 s)                         -> wake_s
        ---- network registration ------------------------------------- phase "attach"
        AT+CEREG?                    every 2 s until +CEREG: 4,<stat>,...  stat = 1 (home) or 5 (roaming)   [max 180 s]
        ---- data call (context id read from AT+CGDCONT?) -------------- phase "data_call"
        AT+CGDCONT?                  +CGDCONT: <cid>,"IP","<APN>","<IP>"  -> cid with an IP allocated (else first)
        AT+MIPCALL?                  "+MIPCALL: 1,<ip>" = already up -> skip the next line
        AT+MIPCALL=1,<cid>           OK, then wait for URC "+MIPCALL: <local ip>"                          [max 60 s]
        ---- UDP datagram to udp_server_ip:udp_server_port ------------- phase "udp_tx"
        AT+MIPOPEN=1,5001,"<udp_server_ip>",<udp_server_port>,1  OK, then URC "+MIPOPEN: 1,1"  (5001 local port, last 1 = UDP)
        AT+MIPSEND=1,"<payload as hex>"                          "+MIPSEND: 1,0,<free buffer>"  OK
        AT+MIPPUSH=1,"<udp_server_ip>",<udp_server_port>         "+MIPPUSH: 1,0"  OK   <- 0 = datagram sent
        ---- downlink receive window (socket still open) --------------- phase "rx_wait"
        wait up to downlink_wait_s for URC "+MIPRUDP: <ip>,<port>,1,<left>,<hex>" -> decode, print, on_downlink()
        AT+MIPCLOSE=1                                            OK, then URC "+MIPCLOSE: 1,0"
        cycle result = OK only if +MIPPUSH status is 0
        if +CEREG shows no Active-Time / Periodic-TAU: note "network did not grant PSM"
        ---- sleep -------------------------------------------------------- phase "sleep"
        DTR LOW
        module: last packet -> AT+GTRRCREL fast RRC release -> idle for T3324 (6 s) -> PSM (uA floor)
        wait sleep_wait_s (240 s, below T3412, so the module does not wake by itself for TAU)
        end of cycle measurement
DTR HIGH at the end (module left awake)
```
Cycle 1 also contains the first network attach that follows `AT+CFUN=1` in Step 1.

**2.3 Power on, UDP, eDRX** (`uc_2_3_edrx.py`)
```
for cycle = 1..N:
        ---- wake up ------------------------------------------------------ phase "wake"
        DTR HIGH, wait 500 ms
        AT                           repeated until OK (max 10 s)                         -> wake_s
        ---- network registration ------------------------------------- phase "attach"
        AT+CEREG?                    every 2 s until +CEREG: 4,<stat>,...  stat = 1 (home) or 5 (roaming)   [max 180 s]
        ---- data call (context id read from AT+CGDCONT?) -------------- phase "data_call"
        AT+CGDCONT?                  +CGDCONT: <cid>,"IP","<APN>","<IP>"  -> cid with an IP allocated (else first)
        AT+MIPCALL?                  "+MIPCALL: 1,<ip>" = already up -> skip the next line
        AT+MIPCALL=1,<cid>           OK, then wait for URC "+MIPCALL: <local ip>"                          [max 60 s]
        ---- UDP datagram to udp_server_ip:udp_server_port ------------- phase "udp_tx"
        AT+MIPOPEN=1,5001,"<udp_server_ip>",<udp_server_port>,1  OK, then URC "+MIPOPEN: 1,1"  (5001 local port, last 1 = UDP)
        AT+MIPSEND=1,"<payload as hex>"                          "+MIPSEND: 1,0,<free buffer>"  OK
        AT+MIPPUSH=1,"<udp_server_ip>",<udp_server_port>         "+MIPPUSH: 1,0"  OK   <- 0 = datagram sent
        ---- downlink receive window (socket still open) --------------- phase "rx_wait"
        wait up to downlink_wait_s for URC "+MIPRUDP: <ip>,<port>,1,<left>,<hex>" -> decode, print, on_downlink()
        AT+MIPCLOSE=1                                            OK, then URC "+MIPCLOSE: 1,0"
        cycle result = OK only if +MIPPUSH status is 0
        AT+CEDRXRDP                  "+CEDRXRDP: <AcT>,<requested>,<granted>,<PTW>"  -> granted eDRX in the report
        ---- sleep -------------------------------------------------------- phase "sleep"
        DTR LOW
        module: AT+GTRRCREL fast RRC release -> eDRX idle: deep sleep, paging window every eDRX cycle
                (Cat-M 81.92 s with 2.56 s PTW, NB-IoT 122.88 s with 10.24 s PTW)
        wait sleep_wait_s (240 s)
        end of cycle measurement
DTR HIGH at the end (module left awake)
```

**2.4 Power on, MQTT publish, PSM / eDRX** (`uc_2_4_mqtt.py`)
```
sleep mode = PSM if PSM = yes, else eDRX if eDRX = yes, else idle DRX (warning)
for cycle = 1..N:
        ---- wake up ------------------------------------------------------ phase "wake"
        DTR HIGH, wait 500 ms
        AT                           repeated until OK (max 10 s)                         -> wake_s
        ---- network registration ------------------------------------- phase "attach"
        AT+CEREG?                    every 2 s until stat = 1 (home) or 5 (roaming)       [max 180 s]
        ---- data call -------------------------------------------------- phase "data_call"
        AT+CGDCONT? -> cid  /  AT+MIPCALL?  /  AT+MIPCALL=1,<cid> -> URC "+MIPCALL: <local ip>"   [max 60 s]
        ---- MQTT transaction ------------------------------------------- phase "mqtt_tx"
        AT+MQTTUSER=1,"<mqtt_username>","<mqtt_password>","<mqtt_client_id>"     OK
        AT+MQTTOPEN=1,"<mqtt_broker>",<mqtt_port>,<clean_session>,<keepalive>    OK, URC "+MQTTOPEN: 1,1"   (1 = connected)
        AT+MQTTSUB=1,"<mqtt_topic>/ack",<sub_qos>                                OK, URC "+MQTTSUB: 1,1"    (1 = subscribed)
        AT+MQTTPUB=1,"<mqtt_topic>",<qos>,<retain>,"<message>"                   OK, URC "+MQTTPUB: 1,1"    (1 = published)
        ---- downlink receive window (still connected) ----------------- phase "rx_wait"
        wait up to downlink_wait_s for URC +MQTTMSG: 1,<qos>,"<topic>","<payload>" -> decode, print, on_downlink()
        AT+MQTTCLOSE=1                                                           OK, URC "+MQTTCLOSE: 1,1"
        cycle result = OK only if +MQTTPUB status is 1
        [eDRX] AT+CEDRXRDP            granted eDRX values for the report
        ---- sleep -------------------------------------------------------- phase "sleep"
        DTR LOW ; module: fast RRC release -> PSM or eDRX ; wait sleep_wait_s (240 s) ; end of cycle
DTR HIGH at the end
```
The connection is closed before every sleep. In PSM the module can't keep a TCP session alive, so a new connection per report is the realistic pattern for a battery device. The report shows the cost of the TCP and MQTT handshakes in the `mqtt_tx` phase, and `mqtt_connect_s` in the cycle timings.

MQTT settings (Step 1 questions or the config JSON):

| Setting | Default | Meaning |
|---|---|---|
| `mqtt_broker` | empty (required) | broker host name or IP |
| `mqtt_port` | `1883` | plain MQTT port |
| `mqtt_client_id` | `OptimPy` | ClientID sent to the broker |
| `mqtt_username`, `mqtt_password` | empty | broker credentials (empty = anonymous) |
| `mqtt_topic` | `optimpy/test` | topic published to |
| `mqtt_sub_topic` | `{topic}/ack` | downlink topic subscribed before publishing; `{topic}` = `mqtt_topic`, so the default is `optimpy/test/ack` (Fibo Test Server publishes its ACK there). Empty = no subscription |
| `mqtt_sub_qos` | `1` | QoS of the subscription |
| `downlink_wait_s` | `5` | receive window after the publish (also used by UDP). 0 = close right away |
| `mqtt_qos` | `1` | 0, 1 (waits for PUBACK) or 2 |
| `mqtt_retain`, `mqtt_clean_session`, `mqtt_keepalive_s` | `0`, `1`, `60` | retain flag, clean session, keep-alive (1 to 300 s) |
| `mqtt_payload_text` | `OptimPy MQTT cycle {cycle}` | message text, at most 1024 bytes. A `"` is replaced by `'`, because a double quote would end the AT parameter |
| `mqtt_client_index`, `mqtt_timeout_s` | `1`, `30` | Fibocom connection number (1 to 6), wait for the +MQTT results |

**2.5 Power on with PSM, deep sleep, DTR wake, no data** (`uc_2_5_psm_sleep.py`)
```
(Step 1 already sent AT+CPSMS=1,,,"<T3412>","<T3324>" and AT+CFUN=1; PSM is forced on for 2.5)
for cycle = 1..N:
        ---- wake up ------------------------------------------------------ phase "wake"
        DTR HIGH, wait 500 ms
        AT                           repeated until OK (max 10 s)                         -> wake_s
        ---- registration check (local query, no radio) ------------------ phase "attach"
        AT+CEREG?                    every 2 s until stat = 1 (home) or 5 (roaming)       [max 180 s]
                                     cycle 1 = first attach after AT+CFUN=1; keeps granted Active-Time / Periodic-TAU
        cycle result = OK if the module answered and is registered
        ---- deep sleep --------------------------------------------------- phase "sleep"
        DTR LOW ; module: T3324 idle (6 s) -> PSM ; wait sleep_wait_s (300 s) ; end of cycle
DTR HIGH at the end
```
Waking the UART with DTR does not contact the network, so the module stays in PSM radio-wise until it has data or T3412 expires. The report's "Sleep floor" column is the PSM deep sleep current, and cycles 2..N show the cost of one DTR wake.

What the AT log looks like for the UDP part of one cycle (from a simulator run):
```
TX   AT+CGDCONT?
RX   +CGDCONT: 1,"IP","","10.45.0.12",0,0,0,0
TX   AT+MIPCALL?
RX   +MIPCALL: 0
TX   AT+MIPCALL=1,1
URC  +MIPCALL: 10.45.0.12
TX   AT+MIPOPEN=1,5001,"217.160.51.223",2026,1
URC  +MIPOPEN: 1,1
TX   AT+MIPSEND=1,"4920616D204F7074696D50792073656E64696E6720746573742064617461"
RX   +MIPSEND: 1,0,2030
TX   AT+MIPPUSH=1,"217.160.51.223",2026
RX   +MIPPUSH: 1,0
URC  +MIPRUDP: 217.160.51.223,2026,1,0,41434B204920616D204F7074696D50792073656E64696E6720746573742064617461
DL   [DOWNLINK UDP] from 217.160.51.223:2026 (34 bytes): ACK I am OptimPy sending test data
TX   AT+MIPCLOSE=1
URC  +MIPCLOSE: 1,0
```

### 8.5 Measurement (`ppk2_controller.py`)
```
measurement thread (runs from Step 0 to the end):
    raw = ppk2.get_data() ; samples_uA, logic = ppk2.get_samples(raw)      (100 000 samples/s)
    split into 10 ms bins (1000 samples): avg uA, peak uA, last logic byte
    each bin is added to: run totals, current cycle (sum, count, peak, bin list), current phase
time base   = sample count / 100 000  (PPK2 clock, not PC clock)
phase/event = set_phase(name) / mark(text), called by the use case at the moment it acts
charge uAh  = sum(uA samples) / 100 000 / 3600
energy mJ   = charge (C) x supply voltage (V) x 1000
```

### 8.6 Report calculations (`report.py`)
* **Steady-state averages**: for 2.2 to 2.5 cycles 2..N are averaged, because cycle 1 contains the first attach. For 2.1 every cycle counts.
* **Sleep floor**: the median of the 10 ms bin averages over the last 30 s of the "sleep" phase. The median ignores paging and TAU spikes.
* **Time to floor**: time from DTR LOW until the 1 s rolling average is at or below max(2 x floor, floor + 5 uA).
* **Transaction charge**: wake + attach + data call + UDP + the sleep-phase tail until the floor is reached.
* **Battery life at the tested interval**: mean current = cycle charge / cycle period, then life = battery mAh / mean mA. For 2.1 the period includes the off time.
* **Projection for 5 min to 24 h intervals**: (transaction charge + floor x (interval - transaction time)) / interval, then life = battery mAh / that current. Values above 10 years are shown as "> 10 years".
* **Phase table**: mean duration, mean current, peak and charge per phase, and each phase's share of the cycle charge.
* **Charts**: average (line) and peak (band) on a log scale from 1 uA to 1 A, phase bands, event markers, the DTR trace from PPK2 D0, and hover read-out. At most 1500 points per chart.

### 8.7 AT logging (`at_client.py`)
* A reader thread splits the UART stream on CR/LF and stores every line with its time. Every line is written and flushed to the log file immediately, so the log is complete even if the PC or USB connection fails mid-run.
* Log format: `YYYY-MM-DD HH:MM:SS.mmm DIR text`. `TX` = sent, `RX` = answer to a command, `URC` = unsolicited line (e.g. `+CEREG`, `+MIPCALL`), `INFO` = OptimPy notes (DTR changes, timeouts).
* `send()` waits for `OK` / `ERROR` / `+CME ERROR` / `+CMS ERROR`. `wait_for()` waits for an asynchronous URC that arrives after the command was sent.
* Unexpected errors and timeouts are counted and listed in the report.

## 9. Project map

```
OptimPy/
  main.py                      entry point (Steps 0-3)
  config_example.json          sample settings for --config
  config_uc_2_5_psm_sleep.json sample settings for use case 2.5 (PSM deep sleep, 300 s)
  requirements.txt             ppk2-api, pyserial
  .vscode/                     launch configurations, settings, extensions
  optimpy/
    settings.py                OptimPyConfig + timer decoding tables
    console_setup.py           Step 0 / Step 1 questions
    at_client.py               UART AT driver + AT log
    ppk2_controller.py         PPK2 power, streaming, cycle/phase statistics
    dtr_control.py             DTR wake / allow-sleep
    module_config.py           common_settings(): the ONE list of module settings + configuration / re-send
    network.py                 CEREG, MIPCALL, UDP and MQTT helpers (with the receive window hook)
    downlink.py                URC handlers: decodes +MIPRUDP / +MIPRTCP / +MQTTMSG / +MQTTBREAK
    downlink_actions.py        on_downlink(): what to do with a server message (edit this)
    report.py                  HTML report (Fibocom colours) + CSV
    ui.py                      console colours (Fibocom palette)
    simulator.py               fake module (incl. MQTT answers) + fake PPK2 for --simulate
    use_cases/
      base.py                  shared context, results, attach_and_send
      uc_2_1_power_off.py      use case 2.1
      uc_2_2_psm.py            use case 2.2
      uc_2_3_edrx.py           use case 2.3
      uc_2_4_mqtt.py           use case 2.4 (MQTT)
      uc_2_5_psm_sleep.py      use case 2.5 (PSM deep sleep only, no data)
```
