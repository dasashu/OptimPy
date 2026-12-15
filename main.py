"""OptimPy - main entry point.

Run from VS Code (F5, launch configurations in .vscode/launch.json) or from a terminal:
    python main.py                      interactive run with PPK2 + module
    python main.py --config cfg.json    repeat a run without questions
    python main.py --simulate           demo without hardware (built-in simulator)

Flow:
    Step 0  ask ports -> open module UART at 115200 -> PPK2 source meter ON -> start measuring
    Step 1  questions 1..5 -> one-time AT configuration (CFUN=0 ... CFUN=1)
    Step 2  run the selected use case (2.1 to 2.5) in a worker thread for N cycles
    Step 3  write the HTML summary (+ CSV, AT log) and open it in the browser
"""

from __future__ import annotations  # modern type hints

import argparse  # command line options
import os  # folders
import sys  # exit codes
import threading  # worker thread + stop event
import time  # timestamps
import webbrowser  # open the report at the end

from optimpy import __version__  # application version
from optimpy import ui  # console colours (Fibocom palette)

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))  # OptimPy project folder (logs are saved here, wherever VS Code starts)
from optimpy.settings import OptimPyConfig, encode_rrc_release  # configuration object + GTRRCREL encoding
from optimpy.console_setup import ask_step0, ask_step1, ask_yes_no, list_serial_ports  # interactive questions + port list
from optimpy.at_client import ATClient  # AT driver with logging
from optimpy.ppk2_controller import PPK2Controller  # PPK2 power + measurement
from optimpy.dtr_control import DtrController  # DTR wake / sleep
from optimpy.module_config import run_initial_configuration  # Step 1 AT sequence
from optimpy.use_cases import REGISTRY  # use case files
from optimpy.use_cases.base import RunContext  # context passed to the use cases
from optimpy.report import build_report  # HTML summary
from optimpy.downlink import DownlinkMonitor  # decodes data / indications sent by the server (+MIPRUDP, +MQTTMSG, ...)


def parse_args():
    """Command line options."""
    p = argparse.ArgumentParser(description="OptimPy - PPK2 power profiling for Fibocom MQ771 / LE270")  # parser
    p.add_argument("--config", help="JSON file saved by a previous run (skips the questions)")  # repeat a run
    p.add_argument("--simulate", action="store_true", help="use the built-in module + PPK2 simulator")  # demo mode
    p.add_argument("--no-browser", action="store_true", help="do not open the report automatically")  # CI / headless
    p.add_argument("--logs", default=os.path.join(PROJECT_DIR, "logs"), help="folder for run outputs (default: <project>/logs)")  # output folder
    return p.parse_args()  # parsed options


def main() -> int:
    """Run OptimPy. Returns the process exit code."""
    args = parse_args()  # read options
    ui.install_safe_print()  # console lines from several threads never run into each other
    print(ui.banner(__version__))  # coloured OptimPy banner (Fibocom blue)
    started = time.time()  # run start time
    stamp = time.strftime("%Y%m%d_%H%M%S")  # date-time of the run, used in every file / folder name
    os.makedirs(args.logs, exist_ok=True)  # create <project>/logs if needed
    cfg = OptimPyConfig.load(args.config) if args.config else OptimPyConfig()  # load or default settings
    if args.simulate:  # command line forces simulation
        cfg.simulate = True  # remember it in the saved config / report

    if not cfg.simulate:  # real hardware needs pyserial and ppk2-api: check now, before any question
        missing = []  # packages that cannot be imported
        for module, package in (("serial", "pyserial"), ("ppk2_api", "ppk2-api")):  # import name, pip name
            try:  # try the import
                __import__(module)  # import by name
            except ImportError:  # not installed in THIS Python
                missing.append(package)  # remember it
        if missing:  # explain how to fix it
            print(ui.bad("ERROR: ") + f"missing Python package(s): {', '.join(missing)} in {sys.executable}")  # which Python is running
            print("  Fix: in the VS Code terminal run   python -m pip install -r requirements.txt")  # install command
            print("  and select the same interpreter: Ctrl+Shift+P -> 'Python: Select Interpreter' (.venv).")  # interpreter hint
            return 2  # exit code 2 = environment not ready

    if args.config and cfg.missing_server():  # placeholder server in a config file
        print(ui.bad("ERROR: ") + cfg.missing_server() + " Then run again.")  # explain before touching hardware
        return 3  # exit code 3 = server not configured

    # ------------------------------------------------------------ Step 0: ports and power
    if not args.config:  # interactive mode
        ask_step0(cfg)  # module port, PPK2 port, voltage
    world = None  # simulator state (simulation only)
    serial_factory = None  # real serial port by default
    sim_ppk = None  # real PPK2 by default
    if cfg.simulate:  # build the simulator
        from optimpy.simulator import SimWorld, FakeModuleSerial, SimPPK2  # simulator classes
        world = SimWorld()  # shared state
        serial_factory = lambda: FakeModuleSerial(world, cfg.module)  # fake UART
        sim_ppk = SimPPK2(world)  # fake PPK2
    at = ATClient(cfg.module_port, os.path.join(args.logs, f"pending_{stamp}_{os.getpid()}_at_log.txt"), baudrate=115200, serial_factory=serial_factory)  # AT log starts here until the use case is known
    run_dir = None  # logs/UC<usecase>_<datetime>/ - created once the use case is chosen in Step 1
    ppk = PPK2Controller(cfg.ppk2_port, cfg.ppk2_source_mv, dtr_channel=cfg.ppk2_dtr_channel, simulator=sim_ppk)  # PPK2 wrapper
    downlink = DownlinkMonitor(at, ppk)  # listens to every unsolicited downlink indication for the whole run
    backend = "uart_dtr" if (cfg.simulate and cfg.dtr_backend == "aux_serial") else cfg.dtr_backend  # the simulator only models the AT port DTR
    dtr = DtrController(at, backend, cfg.dtr_inverted_by_board, ppk2=ppk, settle_s=cfg.wake_settle_s,
                        aux_port=cfg.dtr_aux_port, aux_line=cfg.dtr_aux_line, log=print)  # DTR control (D0 only reads it back)
    stop = threading.Event()  # Ctrl+C flag
    results = []  # use case results
    config_summary = {"commands": []}  # Step 1 answers
    uc = None  # selected use case module
    try:
        ppk.connect()  # open PPK2, calibration, source meter, voltage
        ppk.start()  # start streaming samples
        ppk.power_on()  # Step 0: PPK2 powers the module FIRST (a module USB AT port only exists once the module runs)
        print(f"\nOpening the module AT port {cfg.module_port} (waiting up to {cfg.boot_timeout_s:.0f} s for it to appear) ...")  # progress
        try:
            at.open(initial_dtr=DtrController.serial_dtr_for(True, cfg.dtr_inverted_by_board), wait_s=cfg.boot_timeout_s)  # 115200, DTR HIGH (awake)
        except Exception as exc:  # port missing, busy or wrong name
            print(ui.bad("ERROR: ") + f"cannot open the module port {cfg.module_port}: {exc}")  # the real reason
            print("  - Check the port name in Device Manager (Ports (COM & LPT)) and use the module AT / MAIN_UART port, not the PPK2 port.")  # hint 1
            print("  - 'Access is denied' / 'PermissionError' = another program (Tera Term, QCOM, PuTTY, a previous OptimPy) has the port open: close it.")  # hint 2
            print("  - Ports present now: " + (", ".join(d for d, _ in list_serial_ports()) or "none"))  # what Windows sees
            return 2  # exit code 2 = module port not available
        try:
            dtr.open()  # extra DTR adapter (backend aux_serial); nothing for the other backends
        except Exception as exc:  # adapter missing / busy
            print(ui.bad("ERROR: ") + f"cannot open the DTR adapter {cfg.dtr_aux_port}: {exc}")  # explain
            return 2  # exit code 2 = hardware not available
        dtr.wake()  # DTR HIGH so the module UART is awake

        # -------------------------------------------------------- Step 1: questions + AT configuration
        if not args.config:  # interactive mode
            at.echo_console = False  # keep the questions readable: module output is still written to the AT log
            try:
                ask_step1(cfg)  # questions 1..5 + UDP server
            finally:
                at.echo_console = True  # show the AT traffic again
        if cfg.uses_ats24():  # LE270 + ATS24: the module sleeps by itself, no DTR pin needed
            dtr.backend = "ats24"  # wake / sleep only mark the chart
            at.wake_gap_s = float(cfg.ats24_idle_s)  # AT client sends a wake-up AT after this idle time
        run_name = f"UC{cfg.use_case}_{stamp}"  # <usecase>_<datetime>, e.g. UC2.2_20261212_142335
        run_dir = os.path.join(args.logs, run_name)  # one folder per run
        os.makedirs(run_dir, exist_ok=True)  # create it
        at.move_log(os.path.join(run_dir, f"{run_name}_at_log.txt"))  # AT log renamed to <usecase>_<datetime>_at_log.txt
        cfg.save(os.path.join(run_dir, f"{run_name}_config.json"))  # keep the settings with the results
        if cfg.missing_server():  # placeholder still set: data would go nowhere
            print(ui.bad("ERROR: ") + cfg.missing_server() + " (Step 1 question or the config JSON), then run again.")  # explain
            return 3  # exit code 3 = server not configured
        if world is not None:  # simulator: same real RRC release delay as the module would use
            world.rrc_release_s = encode_rrc_release(cfg.module, cfg.rrc_release_s)[1]  # real seconds after encoding
        print("\nWaiting for the module to answer AT ...")  # progress
        if not at.ping(cfg.boot_timeout_s):  # module silent
            print(ui.bad("ERROR: ") + f"module does not answer AT on {cfg.module_port}")  # error
            print("  - Wrong COM port, or the module is not powered (PPK2 VOUT to VBAT).")  # hint 1
            print("  - If AT+GTLPMMODE=2,1 is stored from an earlier run and MAIN_DTR is LOW (it has a pull-down: a pin")  # hint 2
            print("    only wired to the PPK2 D0 is LOW), the UART sleeps. DTR must be driven HIGH by the USB-UART / adapter.")  # hint 2b
            level = ppk.dtr_level_after(time.time() - 1.0)  # what D0 sees now
            if level is not None:  # PPK2 logic data available
                print(f"  - PPK2 D{cfg.ppk2_dtr_channel} reads DTR {'HIGH' if level else 'LOW'} right now.")  # live evidence
            return 2  # exit code 2 = no module
        config_summary = run_initial_configuration(at, cfg)  # Step 1 AT sequence (once)
        if not config_summary["ok"]:  # something failed
            print("WARNING: some configuration commands failed - see the AT log; continuing")  # warn
        if cfg.dtr_self_test and cfg.use_case != "2.1":  # sleep use cases depend on DTR (2.1 keeps DTR HIGH and cuts power)
            if not dtr.self_test():  # DTR does not control the module: sleep results would be meaningless
                if args.config or not ask_yes_no("DTR does not control the module, so it will not sleep. Continue anyway?", False):  # config run stops; operator decides otherwise
                    print(ui.bad("Stopped: ") + "fix the DTR drive (see the message above), or set \"dtr_self_test\": false to run anyway.")  # how to continue
                    return 4  # exit code 4 = DTR not working
        config_summary["dtr_notes"] = dtr.notes  # self-test and D0 findings for the report

        # -------------------------------------------------------- Step 2: use case in a worker thread
        uc = REGISTRY[cfg.use_case]  # selected use case file
        ctx = RunContext(cfg=cfg, at=at, ppk=ppk, dtr=dtr, stop=stop, settings=config_summary["settings"], downlink=downlink)  # shared context incl. the common settings and the downlink monitor
        holder = {}  # receives the results from the thread

        def worker():  # thread body
            holder["results"] = uc.run(ctx)  # run all cycles

        thread = threading.Thread(target=worker, name=f"usecase-{cfg.use_case}", daemon=True)  # worker thread
        print(f"\nStarting use case {uc.NAME}, {cfg.cycles} cycles. Ctrl+C stops after the current step.")  # progress
        thread.start()  # start it
        try:
            while thread.is_alive():  # wait for the thread
                thread.join(timeout=0.5)  # short joins keep Ctrl+C responsive
        except KeyboardInterrupt:  # Ctrl+C
            print("\nStopping ... (finishing the current step)")  # inform
            stop.set()  # ask the use case to stop
            thread.join(timeout=60)  # let it finish its step
        results = holder.get("results", [])  # collected results
    finally:
        # -------------------------------------------------------- clean up and Step 3: report
        try:
            ppk.stop()  # stop streaming
        except Exception as exc:  # PPK2 lost
            print("PPK2 stop failed:", exc)  # report
        ppk.close()  # power off the module and release the PPK2
        dtr.close()  # release the extra DTR adapter (if any)
        at.close()  # close the UART and the AT log
    if run_dir is None:  # stopped before Step 1 finished
        print(f"Run stopped early. AT log: {os.path.abspath(at.log_path)}")  # the log is still kept
        return 2  # no report without a use case
    path = build_report(run_dir, cfg, results, config_summary, at, started, uc.NAME if uc else "", downlink=downlink)  # HTML summary
    print(ui.section("Report") + "  " + ui.ok(os.path.abspath(path)))  # where it is
    if not args.no_browser:  # open it
        webbrowser.open("file://" + os.path.abspath(path))  # default browser
    return 0 if results and all(r.ok for r in results) else 1  # exit code 0 only if every cycle passed


if __name__ == "__main__":  # executed as a script
    sys.exit(main())  # run and return the exit code
