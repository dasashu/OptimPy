"""HTML summary report + CSV exports, written at the end of a run.

The report is one self-contained HTML file (no internet needed, opens in any browser) with:
* headline tiles: cycles passed, charge and energy per cycle, sleep floor, battery-life estimate
* battery-life projection for several reporting intervals (useful for customer discussions)
* per-cycle table (timings, charge, energy, peak, network-granted timers, notes)
* per-phase breakdown (boot / wake / attach / data call / UDP / sleep / off)
* one current-vs-time chart per cycle (log scale, average + peak envelope) with the DTR level
  recorded on PPK2 logic input D0 underneath, and hover read-out
* the Step 1 configuration sequence with the module answers, AT statistics and failed commands
"""

from __future__ import annotations  # modern type hints

import csv  # CSV exports
import html  # escaping of text placed in the HTML
import json  # chart data embedded for the hover script
import math  # log scale
import os  # paths
import statistics  # medians / means
import time  # report timestamp

from .settings import USE_CASES  # use case titles

ACTIVE_EXCLUDE = ("sleep", "off")  # phases that are NOT counted as "active" radio time


# ---------------------------------------------------------------------------------- helpers
def _esc(value) -> str:
    """HTML-escape any value."""
    return html.escape(str(value))  # protect against <, >, & in module answers


def _fmt_ua(ua) -> str:
    """Format a current given in uA with a sensible unit."""
    if ua is None:  # no value
        return "-"  # placeholder
    if ua >= 1000:  # milliamps
        return f"{ua / 1000:.2f} mA"  # e.g. 25.31 mA
    return f"{ua:.1f} uA"  # e.g. 3.4 uA


def _fmt_life(hours) -> str:
    """Format a battery life in hours as days or years."""
    if hours is None or hours <= 0:  # no estimate possible
        return "-"  # placeholder
    days = hours / 24  # convert to days
    if days >= 3650:  # beyond ~10 years battery self-discharge dominates
        return "> 10 years (battery shelf life limits)"  # cap the claim
    if days >= 365:  # more than a year
        return f"{days / 365:.1f} years"  # years
    if days >= 2:  # more than two days
        return f"{days:.0f} days"  # days
    return f"{hours:.1f} h"  # hours


def time_to_floor(m, phase_name: str = "sleep"):
    """Seconds from the start of the sleep phase until the 1 s rolling average reaches the floor."""
    p = m.phase(phase_name) if m else None  # sleep phase statistics
    floor = m.floor_ua(phase_name) if m else None  # floor current
    if p is None or floor is None:  # nothing to analyse
        return None  # no value
    threshold = max(2 * floor, floor + 5)  # "reached the floor" = within 2x (or +5 uA) of it
    window = [b for b in m.bins if p.t_start_s <= b[0] <= p.t_end_s]  # bins of the phase
    n = 100  # 100 bins x 10 ms = 1 s rolling window
    for i in range(0, max(0, len(window) - n)):  # slide the window
        avg = sum(b[1] for b in window[i:i + n]) / n  # rolling average
        if avg <= threshold:  # floor reached
            return round(window[i][0] - p.t_start_s, 2)  # seconds after the phase start
    return None  # floor never reached


def _downsample(bins: list, max_points: int = 1500) -> list:
    """Reduce the chart data to at most max_points (average of averages, max of peaks)."""
    if len(bins) <= max_points:  # small enough
        return [[b[0], b[1], b[2], b[3]] for b in bins]  # unchanged
    step = math.ceil(len(bins) / max_points)  # bins per point
    out = []  # result
    for i in range(0, len(bins), step):  # each group
        group = bins[i:i + step]  # group of bins
        out.append([group[0][0], sum(g[1] for g in group) / len(group), max(g[2] for g in group), group[-1][3]])  # merged point
    return out  # reduced list


def _svg_chart(m, cid: str, dtr_bit: int) -> str:
    """Build the inline SVG for one cycle: current (log axis) + DTR level strip."""
    pts = _downsample(m.bins)  # chart points
    if not pts:  # no data
        return "<p class='muted'>No PPK2 samples recorded for this cycle.</p>"  # message
    w, h, left, right, top, bottom = 960, 300, 64, 16, 12, 28  # main plot geometry (px)
    dh = 40  # height of the DTR strip
    t_max = max(pts[-1][0], 0.01)  # time span of the cycle
    y_lo, y_hi = 0, 6  # log10(uA) axis range: 1 uA .. 1 A

    def x(t):  # time -> x pixel
        return left + (w - left - right) * t / t_max  # linear time axis

    def y(ua):  # current -> y pixel (log scale)
        v = math.log10(max(ua, 1.0))  # clamp below 1 uA
        v = min(max(v, y_lo), y_hi)  # clamp to the axis
        return top + (h - top - bottom) * (1 - (v - y_lo) / (y_hi - y_lo))  # invert (0 at the bottom)

    parts = [f'<svg viewBox="0 0 {w} {h + dh + 24}" class="chart" id="{cid}" role="img" aria-label="Current versus time, cycle {m.index}">']  # svg root
    for i, ph in enumerate(m.phases):  # phase bands
        x0, x1 = x(ph.t_start_s), x(max(ph.t_end_s, ph.t_start_s))  # band edges
        if i % 2 == 0:  # every other band shaded for readability
            parts.append(f'<rect x="{x0:.1f}" y="{top}" width="{max(x1 - x0, 0.5):.1f}" height="{h - top - bottom}" class="band"/>')  # band
        if x1 - x0 > 34:  # wide enough for a label
            parts.append(f'<text x="{x0 + 3:.1f}" y="{top + 11}" class="bandlabel">{_esc(ph.name)}</text>')  # band label
    for dec, label in ((0, "1 uA"), (1, "10 uA"), (2, "100 uA"), (3, "1 mA"), (4, "10 mA"), (5, "100 mA"), (6, "1 A")):  # log grid
        yy = y(10 ** dec)  # grid line position
        parts.append(f'<line x1="{left}" x2="{w - right}" y1="{yy:.1f}" y2="{yy:.1f}" class="grid"/>')  # grid line
        parts.append(f'<text x="{left - 6}" y="{yy + 4:.1f}" class="tick" text-anchor="end">{label}</text>')  # tick label
    n_ticks = 8  # time ticks
    for k in range(n_ticks + 1):  # time axis labels
        t = t_max * k / n_ticks  # tick time
        parts.append(f'<text x="{x(t):.1f}" y="{h - 8}" class="tick" text-anchor="middle">{t:.0f} s</text>')  # tick label
    env = " ".join(f"{x(p[0]):.1f},{y(p[2]):.1f}" for p in pts)  # peak envelope (top edge)
    base = " ".join(f"{x(p[0]):.1f},{y(p[1]):.1f}" for p in reversed(pts))  # average (bottom edge)
    parts.append(f'<polygon points="{env} {base}" class="peak"/>')  # peak area between average and peak
    avg_line = " ".join(f"{x(p[0]):.1f},{y(p[1]):.1f}" for p in pts)  # average polyline
    parts.append(f'<polyline points="{avg_line}" class="avg"/>')  # average line
    dy0 = h + 10  # top of the DTR strip
    parts.append(f'<text x="{left - 6}" y="{dy0 + 14}" class="tick" text-anchor="end">DTR high</text>')  # strip labels
    parts.append(f'<text x="{left - 6}" y="{dy0 + dh - 2}" class="tick" text-anchor="end">low</text>')  # strip labels
    step_pts = []  # DTR step line
    for p in pts:  # each point
        level = (p[3] >> dtr_bit) & 1  # logic level of the DTR channel
        yy = dy0 + (6 if level else dh - 6)  # high or low position
        if step_pts:  # draw a vertical step
            step_pts.append(f"{x(p[0]):.1f},{step_pts[-1].split(',')[1]}")  # horizontal to new x
        step_pts.append(f"{x(p[0]):.1f},{yy:.1f}")  # new level
    parts.append(f'<polyline points="{" ".join(step_pts)}" class="dtr"/>')  # DTR trace
    for t, text in m.events:  # event markers
        if text.startswith("phase:"):  # phases are already shown as bands
            continue  # skip
        parts.append(f'<line x1="{x(t):.1f}" x2="{x(t):.1f}" y1="{top}" y2="{h - bottom}" class="evt"><title>{_esc(text)} @ {t:.2f} s</title></line>')  # marker
    parts.append(f'<line class="cross" x1="0" x2="0" y1="{top}" y2="{h + dh + 10}" visibility="hidden"/>')  # hover crosshair
    parts.append("</svg>")  # close the svg
    data = json.dumps({"t": [round(p[0], 2) for p in pts], "a": [round(p[1], 1) for p in pts], "p": [round(p[2], 1) for p in pts],
                       "d": [(p[3] >> dtr_bit) & 1 for p in pts], "l": left, "r": right, "w": w, "tmax": t_max})  # hover data
    return "".join(parts) + f"<script type='application/json' id='{cid}-data'>{data}</script>"  # svg + data


# ---------------------------------------------------------------------------------- CSV
def write_csv(run_dir: str, results: list) -> None:
    """Write cycles_summary.csv and one cycle_<n>_bins.csv per cycle (10 ms bins)."""
    prefix = os.path.basename(os.path.normpath(run_dir))  # <usecase>_<datetime>
    with open(os.path.join(run_dir, f"{prefix}_cycles_summary.csv"), "w", newline="", encoding="utf-8") as fh:  # summary file
        wr = csv.writer(fh)  # csv writer
        wr.writerow(["cycle", "ok", "duration_s", "charge_uAh", "energy_mJ", "avg_uA", "peak_uA", "sleep_floor_uA", "timings", "notes"])  # header
        for r in results:  # each cycle
            m = r.measurement  # PPK2 data
            wr.writerow([r.index, r.ok, f"{m.duration_s:.2f}", f"{m.charge_uah:.3f}", f"{m.energy_mj:.3f}", f"{m.avg_ua:.2f}",
                         f"{m.max_ua:.1f}", m.floor_ua("sleep") or "", json.dumps(r.timings), " | ".join(r.notes)])  # row
    for r in results:  # per-cycle bin files
        with open(os.path.join(run_dir, f"{prefix}_cycle_{r.index}_bins.csv"), "w", newline="", encoding="utf-8") as fh:  # bins file
            wr = csv.writer(fh)  # csv writer
            wr.writerow(["t_s", "avg_uA", "peak_uA", "logic_bits"])  # header
            wr.writerows(r.measurement.bins)  # every 10 ms bin


# ---------------------------------------------------------------------------------- HTML
def _test_setup(cfg, results: list) -> list:
    """(label, text) pairs for the header: protocol, payload, PSM / eDRX and the normal configuration."""
    timers = cfg.describe_timers()  # requested timers, decoded
    granted = next((r.network for r in results if "active_time" in r.network), {})  # first cycle with network-granted PSM timers
    if cfg.use_case == "2.5":  # no data
        proto, payload = "None (no data, PSM deep sleep only)", "-"  # nothing sent
    elif cfg.use_case == "2.4":  # MQTT
        proto = f"MQTT over TCP -> {cfg.mqtt_broker}:{cfg.mqtt_port}, QoS {cfg.mqtt_qos}, topic {cfg.mqtt_topic}"  # broker
        payload = cfg.mqtt_payload_text  # message text
    else:  # UDP
        proto = f"UDP -> {cfg.udp_server_ip}:{cfg.udp_server_port} (socket {cfg.udp_socket_id})"  # server
        payload = cfg.udp_payload_text  # datagram text
    if cfg.psm_enabled:  # PSM on
        psm = f"ON - T3412 {timers['T3412 (Periodic-TAU) requested']}, T3324 {timers['T3324 (Active-Time) requested']}"  # requested
        if granted:  # what the network gave
            psm += f" | network: TAU {granted.get('periodic_tau', '?')}, active {granted.get('active_time', '?')}"  # granted
    else:  # PSM off
        psm = "OFF (AT+CPSMS=0)"  # off
    edrx = (f"ON - Cat-M {timers['eDRX Cat-M requested']}; NB-IoT {timers['eDRX NB-IoT requested']}" if cfg.edrx_enabled else "OFF (AT+CEDRXS=0)")  # eDRX
    if cfg.use_case == "2.1":  # power off between cycles
        timing = f"power off {cfg.off_time_s:g} s between cycles"  # off time
    else:  # sleep use cases
        timing = f"sleep {cfg.sleep_wait_s:g} s, then {'UART wake (ATS24)' if cfg.uses_ats24() else 'DTR wake'}"  # sleep time
    rx = "-" if cfg.use_case == "2.5" else (f"{cfg.downlink_wait_s:g} s receive window" + (f", subscribed to {cfg.sub_topic()}" if cfg.use_case == "2.4" and cfg.sub_topic() else ""))  # downlink
    return [
        ("Protocol", proto),  # transport and destination
        ("Payload", payload),  # what is sent
        ("PSM", psm),  # PSM settings
        ("eDRX", edrx),  # eDRX settings
        ("RAI / RRC release", f"{cfg.rrc_release_s:g} s (AT+GTRRCREL, same on every module)"),  # RAI
        ("APN / registration", f"APN {cfg.apn or '(network provided)'}, AT+CEREG={cfg.cereg_mode}, AT+CMEE={cfg.cmee_mode}"),  # network config
        ("Sleep / wake", f"{timing}; " + (f"AT+GTLPMMODE=0 + ATS24={cfg.ats24_idle_s} (UART sleeps after {cfg.ats24_idle_s} s idle, no DTR)" if cfg.uses_ats24()
                                           else f"AT+GTLPMMODE={cfg.lpm_dtr_mode} (DTR low = sleep, driver {cfg.dtr_backend})")),  # timing
        ("Downlink", rx),  # receive window
    ]


def build_report(run_dir: str, cfg, results: list, config_summary: dict, at_client, started: float, uc_name: str, downlink=None) -> str:
    """Write report.html in run_dir and return its path."""
    results = [r for r in results if r.measurement is not None]  # only cycles with measurements
    prefix = os.path.basename(os.path.normpath(run_dir))  # <usecase>_<datetime>, used in every file name
    write_csv(run_dir, results)  # CSV exports next to the report
    ok = sum(1 for r in results if r.ok)  # cycles passed
    steady = results[1:] if (len(results) > 1 and cfg.use_case in ("2.2", "2.3", "2.4", "2.5")) else results  # cycle 1 includes the first attach
    charge = [r.measurement.charge_uah for r in steady]  # charge per cycle
    energy = [r.measurement.energy_mj for r in steady]  # energy per cycle
    floors = [f for f in (r.measurement.floor_ua("sleep") for r in steady) if f is not None]  # sleep floors
    off_ua = [r.measurement.phase("off").avg_ua for r in steady if r.measurement.phase("off")]  # off current (2.1)
    mean = lambda v: statistics.mean(v) if v else None  # safe mean helper
    avg_charge, avg_energy, floor = mean(charge), mean(energy), mean(floors)  # headline values
    active = []  # charge / duration of the active part of each cycle
    for r in steady:  # each cycle
        m = r.measurement  # PPK2 data
        a_ph = [p for p in m.phases if p.name not in ACTIVE_EXCLUDE]  # active phases
        q_act = sum(p.charge_uah for p in a_ph)  # charge of the active phases (uAh)
        s_act = sum(p.duration_s for p in a_ph)  # duration of the active phases (s)
        sp, ttf = m.phase("sleep"), time_to_floor(m)  # sleep phase and time until the floor is reached
        if sp is not None and ttf is not None:  # the tail after TX (RRC release, T3324 / PTW) belongs to the transaction
            tail = [b for b in m.bins if sp.t_start_s <= b[0] <= sp.t_start_s + ttf]  # bins of the tail
            q_act += sum(b[1] for b in tail) * 0.01 / 3600  # 10 ms bins: uA x 0.01 s -> uAs -> uAh
            s_act += ttf  # add the tail duration
        active.append((q_act, s_act))  # (uAh, s)
    act_uah = mean([a[0] for a in active])  # mean active charge
    act_s = mean([a[1] for a in active])  # mean active duration
    base_ua = floor if cfg.use_case in ("2.2", "2.3", "2.4", "2.5") else (mean(off_ua) or 0.0)  # current between transactions
    if cfg.use_case == "2.1":  # power-off case: add the boot/attach of every cycle, nothing between
        period_s = (mean([r.measurement.duration_s for r in steady]) or 0) + cfg.off_time_s  # cycle period as tested
    else:  # PSM / eDRX
        period_s = mean([r.measurement.duration_s for r in steady]) or 0  # wake + tx + 4 min sleep
    life_h = None  # battery life at the tested interval
    if avg_charge and period_s:  # data available
        avg_ma = (avg_charge / 1000) / (period_s / 3600)  # mean current over the period (mA)
        life_h = cfg.battery_mah / avg_ma if avg_ma > 0 else None  # hours

    projections = []  # battery life for typical reporting intervals
    if act_uah is not None and base_ua is not None and act_s is not None:  # data available
        for label, interval in (("every 5 min", 300), ("every 15 min", 900), ("every hour", 3600), ("every 6 h", 21600), ("once a day", 86400)):  # intervals
            if interval <= act_s:  # interval shorter than the transaction itself
                continue  # meaningless
            per_cycle_uah = act_uah + base_ua * (interval - act_s) / 3600  # active + floor for the rest of the interval
            avg_ma = per_cycle_uah / 1000 / (interval / 3600)  # mean current (mA)
            projections.append((label, avg_ma * 1000, cfg.battery_mah / avg_ma if avg_ma else None))  # (label, uA, hours)

    phase_names = []  # phase order as first seen
    for r in results:  # each cycle
        for p in r.measurement.phases:  # each phase
            if p.name not in phase_names:  # new name
                phase_names.append(p.name)  # keep the order
    phase_rows = []  # per-phase averages
    for name in phase_names:  # each phase
        stats = [r.measurement.phase(name) for r in steady if r.measurement.phase(name)]  # stats per cycle
        if not stats:  # phase only in cycle 1
            continue  # skip
        dur, cur = mean([s.duration_s for s in stats]), mean([s.avg_ua for s in stats])  # averages
        q = mean([s.charge_uah for s in stats])  # mean charge
        share = 100 * q / avg_charge if avg_charge else 0  # share of the cycle charge
        phase_rows.append((name, dur, cur, max(s.max_ua for s in stats), q, share))  # row

    sim = cfg.simulate  # simulation flag
    title = f"OptimPy report - {cfg.module} - use case {cfg.use_case}"  # page title
    out = []  # html pieces
    out.append(f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_esc(title)}</title><style>
/* Fibocom colour scheme, sampled from the Fibocom logo and document cover:
   logo blue #0098D8, line blue #0086CD, steel blue #81ABC6, mist #C5D6E2, ink grey #4D4D4D */
:root{{--fb:#0098d8;--fb-line:#0086cd;--fb-deep:#0071b3;--fb-navy:#06233f;--fb-steel:#81abc6;--fb-mist:#c5d6e2;--fb-ice:#eef5fa;
--bg:#f4f8fb;--surface:#ffffff;--ink:#1f2a33;--ink2:#4d4d4d;--ink3:#6b7a86;--line:#dbe6ee;
--s1:var(--fb);--s1l:var(--fb-steel);--band:var(--fb-ice);--good:#0aa36a;--crit:#dc3c3d;--warn:#fbb315}}
@media (prefers-color-scheme: dark){{:root{{--bg:#07131f;--surface:#0d2033;--ink:#e8f1f7;--ink2:#b5c7d4;--ink3:#8aa1b3;--line:#1d3a55;--band:#10283f;--fb-ice:#10283f;--s1l:#3f6f93}}}}
*{{box-sizing:border-box}}
body{{font-family:"Segoe UI",system-ui,-apple-system,Roboto,"Open Sans",sans-serif;background:var(--bg);color:var(--ink);margin:0}}
.wrap{{max-width:1180px;margin:0 auto;padding:0 28px 40px}}
.hero{{position:relative;color:#fff;background:radial-gradient(1200px 400px at 85% -20%,rgba(0,152,216,.55),transparent 60%),linear-gradient(120deg,var(--fb-navy) 0%,#0a3a63 45%,var(--fb-line) 100%);padding:34px 0 120px;overflow:hidden}}
.hero .wrap{{position:relative;z-index:2}}
.brand{{display:flex;align-items:center;gap:12px;font-weight:700;letter-spacing:.5px}}
.brand .mark{{width:38px;height:38px;border-radius:10px;background:linear-gradient(135deg,#29b6f0,var(--fb));display:grid;place-items:center;box-shadow:0 6px 18px rgba(0,152,216,.45)}}
.brand .name{{font-size:22px}} .brand .name b{{color:#7fd3f7}} .brand .tag{{font-size:12px;font-weight:500;opacity:.75;letter-spacing:2px;text-transform:uppercase;margin-left:6px}}
.hero h1{{font-size:34px;font-weight:300;margin:22px 0 6px;letter-spacing:.3px}} .hero h1 b{{font-weight:700}}
.hero .sub{{opacity:.85;font-size:14px;max-width:820px}}
.chips{{display:flex;flex-wrap:wrap;gap:8px;margin-top:16px}}
.chip{{background:rgba(255,255,255,.12);border:1px solid rgba(255,255,255,.25);backdrop-filter:blur(4px);border-radius:999px;padding:5px 12px;font-size:12.5px}}
.chip b{{color:#9fe0fb;font-weight:600}}
.cfg{{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:8px;margin-top:14px;max-width:1080px}}
.cfg div{{background:rgba(255,255,255,.08);border:1px solid rgba(255,255,255,.18);border-radius:10px;padding:7px 11px;font-size:12.5px;line-height:1.4}}
.cfg span{{display:block;font-size:10.5px;letter-spacing:.8px;text-transform:uppercase;color:#9fe0fb;font-weight:600}}
.hero svg.waves{{position:absolute;left:0;bottom:-2px;width:100%;height:120px;z-index:1}}
.simbadge{{display:inline-block;margin-top:14px;background:var(--warn);color:#0b0b0b;font-weight:700;font-size:12.5px;padding:6px 14px;border-radius:999px;box-shadow:0 4px 14px rgba(251,179,21,.4)}}
section.card{{overflow-x:auto}} details.atlog summary{{cursor:pointer;color:var(--fb-deep);font-weight:600;margin:8px 0}} details.atlog pre{{max-height:520px;overflow:auto;background:#06233F;color:#C5D6E2;padding:12px;border-radius:8px;font-size:12px;line-height:1.45}} td.net{{min-width:210px;font-size:12px;color:var(--ink2)}} .notes{{margin-top:6px;color:var(--fb-deep);font-weight:600}}
.banner{{background:var(--warn);color:#0b0b0b;padding:10px 14px;border-radius:10px;font-weight:600;margin:0 0 14px;box-shadow:0 4px 14px rgba(251,179,21,.35)}}
.tiles{{display:grid;grid-template-columns:repeat(auto-fit,minmax(165px,1fr));gap:14px;margin:-78px 0 10px;position:relative;z-index:3}}
.tile{{background:var(--surface);border-radius:14px;padding:16px 16px 14px;box-shadow:0 10px 30px rgba(6,35,63,.12);border-top:4px solid var(--fb);transition:transform .15s}}
.tile:hover{{transform:translateY(-3px)}}
.tile .v{{font-size:26px;font-weight:700;color:var(--fb-deep);line-height:1.15}} .tile .k{{font-size:12px;color:var(--ink3);margin-top:6px}}
.tile.hero-tile{{background:linear-gradient(135deg,var(--fb) 0%,var(--fb-deep) 100%);border-top-color:#7fd3f7}} .tile.hero-tile .v,.tile.hero-tile .k{{color:#fff}}
@media (prefers-color-scheme: dark){{.tile .v{{color:#5cc6f2}}}}
section.card{{background:var(--surface);border-radius:14px;padding:18px 20px;margin:18px 0;box-shadow:0 4px 18px rgba(6,35,63,.06);border:1px solid var(--line)}}
h2{{font-size:17px;margin:0 0 12px;display:flex;align-items:center;gap:10px;color:var(--ink)}}
h2:before{{content:"";width:6px;height:20px;border-radius:3px;background:linear-gradient(180deg,#29b6f0,var(--fb-deep))}}
.muted{{color:var(--ink3);font-size:13px}}
table{{border-collapse:separate;border-spacing:0;width:100%;font-size:13px}}
th,td{{border-bottom:1px solid var(--line);padding:8px 10px;text-align:left;vertical-align:top}}
th{{background:var(--fb-ice);color:var(--fb-deep);font-weight:600;font-size:12px;text-transform:uppercase;letter-spacing:.4px}}
@media (prefers-color-scheme: dark){{th{{color:#8fd4f3}}}}
tr:first-child th:first-child{{border-top-left-radius:8px}} tr:first-child th:last-child{{border-top-right-radius:8px}}
tbody tr:hover td,table tr:hover td{{background:rgba(0,152,216,.05)}}
td.n{{text-align:right;font-variant-numeric:tabular-nums}}
.ok,.bad{{font-weight:700;font-size:11.5px;letter-spacing:.5px}} .ok:before,.bad:before{{content:"";display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:6px;vertical-align:middle}}
.ok{{color:var(--good)}} .ok:before{{background:var(--good)}} .bad{{color:var(--crit)}} .bad:before{{background:var(--crit)}}
.share{{display:flex;align-items:center;gap:8px;justify-content:flex-end}} .share .bar{{height:8px;border-radius:4px;background:linear-gradient(90deg,#29b6f0,var(--fb-deep));min-width:2px}}
.chartbox{{background:var(--surface);border:1px solid var(--line);border-radius:12px;padding:10px;position:relative;margin-bottom:12px}}
svg.chart{{width:100%;height:auto;font-size:11px}} .grid{{stroke:var(--line);stroke-width:1}} .tick,.bandlabel{{fill:var(--ink3)}} .bandlabel{{font-weight:600;fill:var(--fb-deep)}} .band{{fill:var(--band)}}
.avg{{fill:none;stroke:var(--s1);stroke-width:2;stroke-linejoin:round}} .peak{{fill:var(--s1l);opacity:.45}} .dtr{{fill:none;stroke:var(--ink2);stroke-width:2}}
.evt{{stroke:var(--fb-steel);stroke-dasharray:3 3;stroke-width:1}} .cross{{stroke:var(--fb-deep);stroke-width:1}}
.tip{{position:absolute;pointer-events:none;background:var(--fb-navy);color:#fff;border-radius:8px;padding:7px 10px;font-size:12px;display:none;box-shadow:0 6px 18px rgba(6,35,63,.35)}}
.legend{{font-size:12px;color:var(--ink3);margin:0 0 10px}} .sw{{display:inline-block;width:14px;height:10px;margin:0 4px 0 12px;vertical-align:middle;border-radius:2px}}
details{{border-top:1px solid var(--line);padding-top:6px}} details summary{{cursor:pointer;font-weight:600;margin:8px 0;color:var(--fb-deep)}}
code{{font-size:12px;background:var(--fb-ice);padding:1px 5px;border-radius:4px}} a{{color:var(--fb-deep)}}
footer{{text-align:center;color:var(--ink3);font-size:12px;padding:20px 0 30px}} footer b{{color:var(--fb)}}
</style></head><body>""")  # page head and style
    mode_txt = " + ".join(x for x in ("PSM" if cfg.psm_enabled else "", "eDRX" if cfg.edrx_enabled else "") if x) or "none"  # low-power features
    chips = [("Module", cfg.module), ("Use case", cfg.use_case), ("Cycles", len(results)), ("Low power", mode_txt),
             ("Supply", f"{cfg.ppk2_source_mv / 1000:.2f} V"), ("Port", f"{cfg.module_port} @115200")]  # header chips
    out.append("<header class='hero'><div class='wrap'>"
               "<div class='brand'><div class='mark'><svg width='22' height='22' viewBox='0 0 24 24' fill='none' stroke='#fff' stroke-width='2.2' stroke-linecap='round'>"
               "<path d='M3 13h3l2-6 4 12 3-9 2 3h4'/></svg></div><div class='name'>Optim<b>Py</b></div><div class='tag'>Power profiling</div></div>"
               f"<h1><b>{_esc(cfg.module)}</b> &middot; use case {_esc(cfg.use_case)}</h1>"
               f"<div class='sub'>{_esc(USE_CASES.get(cfg.use_case, uc_name))}<br>"
               f"Run started {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(started))} &middot; report written {time.strftime('%Y-%m-%d %H:%M:%S')}</div>"
               "<div class='chips'>" + "".join(f"<span class='chip'>{_esc(k)} <b>{_esc(v)}</b></span>" for k, v in chips) + "</div>"
               "<div class='cfg'>" + "".join(f"<div><span>{_esc(k)}</span>{_esc(v)}</div>" for k, v in _test_setup(cfg, results)) + "</div>"
               + "".join(f"<div class='simbadge' style='background:#dc3c3d;color:#fff'>{_esc(n)}</div>" for n in config_summary.get("dtr_notes", []) if "FAILED" in n or "not reaching" in n)
               + ("<div class='simbadge'>SIMULATED RUN &middot; values come from the built-in simulator, not from a PPK2 measurement</div>" if sim else "") + "</div>"
               "<svg class='waves' viewBox='0 0 1440 120' preserveAspectRatio='none' aria-hidden='true'>"
               "<path d='M0,58 C360,96 900,92 1440,22 L1440,120 L0,120 Z' fill='#81abc6' opacity='.55'/>"
               "<path d='M0,86 C420,64 980,62 1440,92 L1440,120 L0,120 Z' fill='#c5d6e2' opacity='.8'/>"
               "<path d='M0,40 C380,80 920,76 1440,6' fill='none' stroke='#29b6f0' stroke-width='2.5'/>"
               "<path d='M0,104 C420,84 980,82 1440,112 L1440,120 L0,120 Z' fill='var(--bg)'/></svg></header><main class='wrap'>")  # hero header
    steady_note = " (cycles 2..N; cycle 1 includes the first network attach)" if steady is not results else ""  # explain averaging
    tiles = [  # (value, label)
        (f"{ok} / {len(results)}", "cycles woken and registered (no data)" if cfg.use_case == "2.5" else "cycles with data sent (UDP / MQTT)"),
        (f"{avg_charge:.1f} uAh" if avg_charge is not None else "-", "charge per cycle" + steady_note),
        (f"{avg_energy:.1f} mJ" if avg_energy is not None else "-", "energy per cycle"),
        (f"{act_s:.1f} s" if act_s is not None else "-", "active time per cycle (until sleep floor)"),
        (_fmt_ua(floor) if cfg.use_case != "2.1" else _fmt_ua(mean(off_ua)), "sleep floor (median, last 30 s)" if cfg.use_case != "2.1" else "current while off"),
        (_fmt_life(life_h), f"battery life at tested interval ({cfg.battery_mah:.0f} mAh)"),
    ]
    out.append("<div class='tiles'>" + "".join(f"<div class='tile{' hero-tile' if i == len(tiles) - 1 else ''}'><div class='v'>{_esc(v)}</div><div class='k'>{_esc(k)}</div></div>"
                                              for i, (v, k) in enumerate(tiles)) + "</div>")  # tiles (battery life highlighted)

    if projections:  # battery projections
        what_tx = "Charge per DTR wake (wake, registration check and the tail until the PSM floor is reached, no data: " if cfg.use_case == "2.5" else \
            "Charge per transaction (wake, attach, data call, UDP / MQTT and the tail until the sleep floor is reached: "  # what one event contains
        out.append(f"<h2>Battery-life projection by {'wake' if cfg.use_case == '2.5' else 'reporting'} interval</h2><p class='muted'>" + what_tx +
                   f"{act_uah:.1f} uAh over {act_s:.1f} s) + {_fmt_ua(base_ua)} for the rest of the interval, {cfg.battery_mah:.0f} mAh battery. "
                   "Estimate only: ignores battery self-discharge, temperature, periodic TAU and network-dependent paging changes.</p>")  # explanation
        out.append("<table><tr><th>Report</th><th>Average current</th><th>Estimated battery life</th></tr>" + "".join(
            f"<tr><td>{_esc(l)}</td><td class='n'>{_fmt_ua(ua)}</td><td class='n'>{_fmt_life(hrs)}</td></tr>" for l, ua, hrs in projections) + "</table>")  # table

    out.append("<h2>Cycles</h2><table><tr><th>#</th><th>Result</th><th>Wake/boot</th><th>Attach</th><th>Data call</th><th>UDP / MQTT</th>"
               "<th>Duration</th><th>Charge</th><th>Energy</th><th>Avg</th><th>Peak</th><th>Sleep floor</th><th>To floor</th><th>Network / notes</th></tr>")  # header
    for r in results:  # each cycle
        m = r.measurement  # PPK2 data
        t = r.timings  # host timings
        wake = t.get("wake_s", t.get("boot_s"))  # wake or boot time
        fl = m.floor_ua("sleep")  # sleep floor
        ttf = time_to_floor(m)  # time to floor
        net = "<br>".join(f"{_esc(k)}: {_esc(v)}" for k, v in r.network.items())  # network info
        out.append(f"<tr><td>{r.index}</td><td class='{'ok' if r.ok else 'bad'}'>{'OK' if r.ok else 'FAIL'}</td>"
                   f"<td class='n'>{wake if wake is not None else '-'} s</td><td class='n'>{t.get('attach_s', '-')} s</td><td class='n'>{t.get('data_call_s', '-')} s</td>"
                   f"<td class='n'>{t.get('udp_s', '-')} s</td><td class='n'>{m.duration_s:.1f} s</td><td class='n'>{m.charge_uah:.1f} uAh</td>"
                   f"<td class='n'>{m.energy_mj:.1f} mJ</td><td class='n'>{_fmt_ua(m.avg_ua)}</td><td class='n'>{_fmt_ua(m.max_ua)}</td>"
                   f"<td class='n'>{_fmt_ua(fl)}</td><td class='n'>{ttf if ttf is not None else '-'}{' s' if ttf is not None else ''}</td>"
                   f"<td class='net'>{net}<div class='notes'>{'<br>'.join(_esc(n) for n in r.notes)}</div></td></tr>")  # row
    out.append("</table><p class='muted'>Wake/boot, attach, data call and UDP / MQTT are host-side durations of the AT exchanges. "
               "Charge, energy, average and peak come from the PPK2 samples (100 kS/s). \"To floor\" = time from DTR low until the 1 s average is within 2x of the sleep floor.</p>")  # footnote

    if downlink is not None and cfg.use_case != "2.5":  # downlink section (2.5 sends no data): everything the server sent, in arrival order
        msgs = sorted(downlink.messages + downlink.events, key=lambda d: d["t"])  # data + indications
        wait = cfg.downlink_wait_s  # receive window length
        what = (f"subscribed topic <code>{_esc(cfg.sub_topic())}</code>" if cfg.use_case == "2.4" else f"UDP replies from {_esc(cfg.udp_server_ip)}:{cfg.udp_server_port}")  # source
        out.append(f"<h2>Downlink messages (server to module)</h2><p class='muted'>Receive window {wait:g} s after each uplink, listening for {what}. "
                   f"{len(downlink.messages)} message(s), {len(downlink.events)} other indication(s) received.</p>")  # intro
        if msgs:  # something was received
            out.append("<table><tr><th>Time</th><th>Cycle</th><th>Type</th><th>From</th><th>Size</th><th>Decoded text</th><th>Hex</th></tr>" + "".join(
                f"<tr><td>{time.strftime('%H:%M:%S', time.localtime(d['t']))}</td><td class='n'>{d.get('cycle', '-')}</td><td>{_esc(d['kind'])}</td>"
                f"<td>{_esc(d.get('source', ''))}</td><td class='n'>{d['bytes'] if 'bytes' in d else '-'}</td><td><b>{_esc(d['text'])}</b></td>"
                f"<td><code>{_esc(d.get('hex', '')[:64])}{'...' if len(d.get('hex', '')) > 64 else ''}</code></td></tr>" for d in msgs) + "</table>")  # rows
        else:  # nothing received
            out.append("<p>No downlink received. A UDP reply only arrives while the socket is open and an MQTT message only while the client is subscribed; "
                       "check that the server answers within the receive window (downlink_wait_s).</p>")  # hint

    if phase_rows:  # phase breakdown
        out.append(f"<h2>Where the energy goes (average per cycle{_esc(steady_note)})</h2><table><tr><th>Phase</th><th>Duration</th><th>Avg current</th><th>Peak</th><th>Charge</th><th>Share of cycle charge</th></tr>")  # header
        for name, dur, cur, pk, q, share in phase_rows:  # each phase
            out.append(f"<tr><td>{_esc(name)}</td><td class='n'>{dur:.2f} s</td><td class='n'>{_fmt_ua(cur)}</td><td class='n'>{_fmt_ua(pk)}</td>"
                       f"<td class='n'>{q:.2f} uAh</td><td class='n'><div class='share'><span class='bar' style='width:{max(share, 0.5) * 1.6:.0f}px'></span>{share:.1f} %</div></td></tr>")  # row with bar
        out.append("</table>")  # close

    out.append("<h2>Current traces</h2><div class='legend'><span class='sw' style='background:var(--s1)'></span>average current (10 ms bins)"
               "<span class='sw' style='background:var(--s1l)'></span>peak within each bin<span class='sw' style='background:var(--ink2);height:2px'></span>"
               f"DTR level on PPK2 D{cfg.ppk2_dtr_channel} &middot; shaded bands = phases &middot; dashed lines = events (hover for details)</div>")  # legend
    for r in results:  # one chart per cycle
        cid = f"c{r.index}"  # element id
        out.append(f"<details {'open' if r.index <= 2 else ''}><summary>Cycle {r.index} - {r.measurement.charge_uah:.1f} uAh, {r.measurement.energy_mj:.1f} mJ</summary>"
                   f"<div class='chartbox'>{_svg_chart(r.measurement, cid, cfg.ppk2_dtr_channel)}<div class='tip'></div></div>"
                   "<table><tr><th>Time</th><th>Event</th></tr>" + "".join(f"<tr><td class='n'>{t:.2f} s</td><td>{_esc(e)}</td></tr>" for t, e in r.measurement.events) + "</table></details>")  # chart + events

    out.append("<h2>Configuration</h2><table>")  # configuration table
    rows = [("Module", cfg.module), ("Use case", cfg.use_case), ("Cycles requested", cfg.cycles), ("PSM", "yes" if cfg.psm_enabled else "no"),
            ("eDRX", "yes" if cfg.edrx_enabled else "no"), ("APN", cfg.apn or "(network provided)"), ("UDP server" if cfg.use_case != "2.4" else "MQTT broker",
             f"{cfg.udp_server_ip}:{cfg.udp_server_port}" if cfg.use_case != "2.4" else f"{cfg.mqtt_broker}:{cfg.mqtt_port}, topic {cfg.mqtt_topic}, QoS {cfg.mqtt_qos}, ClientID {cfg.mqtt_client_id}"),
            ("Sleep wait (2.2 to 2.5)", f"{cfg.sleep_wait_s:.0f} s"), ("Off time (2.1)", f"{cfg.off_time_s:.0f} s"),
            ("DTR control", f"{cfg.dtr_backend}" + (f" ({cfg.dtr_aux_port} {cfg.dtr_aux_line.upper()})" if cfg.dtr_backend == "aux_serial" else "")
             + f", board inversion {cfg.dtr_inverted_by_board}, read back on PPK2 D{cfg.ppk2_dtr_channel}"
             + ("".join(f" | {n}" for n in config_summary.get("dtr_notes", [])))),
            ("RAI / fast RRC release", f"{cfg.rrc_release_s:g} s (same real delay on MQ771 and LE270)")] + list(cfg.describe_timers().items())  # rows
    out.append("".join(f"<tr><th>{_esc(k)}</th><td>{_esc(v)}</td></tr>" for k, v in rows) + "</table>")  # table
    settings = config_summary.get("settings", [])  # common settings shared by every use case
    if settings:  # table of the common settings
        out.append("<h2>Common module settings (identical for every use case)</h2><table><tr><th>Setting</th><th>Command accepted</th>"
                   "<th>Kept over power off</th><th>Read back</th><th>Notes</th></tr>" + "".join(
            f"<tr><td>{_esc(st.name)}</td><td><code>{_esc(st.applied or 'NOT ACCEPTED')}</code></td><td>{'yes (NV)' if st.persistent else 'no, re-sent after power-on'}</td>"
            f"<td><code>{_esc(st.readback)}</code></td><td>{'<br>'.join(_esc(n) for n in st.notes)}</td></tr>" for st in settings) + "</table>")  # rows
    out.append("<h2>Step 1 AT configuration (sent once)</h2><table><tr><th>Command</th><th>Module answer</th></tr>" + "".join(
        f"<tr><td><code>{_esc(c)}</code></td><td><code>{_esc(a)}</code></td></tr>" for c, a in config_summary.get("commands", [])) + "</table>")  # sequence
    st = at_client.stats  # AT statistics
    out.append(f"<h2>AT log</h2><p>{st['commands']} commands sent, {st['errors']} not OK ({st['timeouts']} timeouts). "
               f"Full TX/RX/URC log with timestamps: <a href='{_esc(os.path.basename(at_client.log_path))}'>{_esc(os.path.basename(at_client.log_path))}</a> &middot; "
               f"data: <a href='{prefix}_cycles_summary.csv'>{prefix}_cycles_summary.csv</a>, {prefix}_cycle_&lt;n&gt;_bins.csv &middot; "
               f"<a href='{prefix}_config.json'>{prefix}_config.json</a> (re-run with <code>python main.py --config {prefix}_config.json</code>)</p>")  # links
    out.append("<p class='muted'>The links work when this report is opened from its run folder (<code>logs/" + _esc(prefix) + "/</code>). "
               "The full AT log is also included below, so the report stays complete when it is copied or e-mailed on its own.</p>")  # where the files are
    try:  # embed the AT log so the report is self-contained
        with open(at_client.log_path, encoding="utf-8", errors="replace") as fh:  # log written by ATClient
            log_text = fh.read()  # whole log (a few hundred kB at most)
    except OSError:  # log not readable
        log_text = ""  # nothing to embed
    if log_text:  # embed it, collapsed by default
        out.append(f"<details class='atlog'><summary>Show the full AT log ({log_text.count(chr(10))} lines)</summary>"
                   f"<pre>{_esc(log_text)}</pre></details>")  # collapsible block
    if at_client.failed_commands:  # unexpected failures
        out.append("<table><tr><th>Failed command</th><th>Result</th></tr>" + "".join(
            f"<tr><td><code>{_esc(c)}</code></td><td>{_esc(f)}</td></tr>" for c, f in at_client.failed_commands) + "</table>")  # list
    out.append("""<script>
document.querySelectorAll('.chartbox').forEach(function(box){
  var svg=box.querySelector('svg'); if(!svg) return; var d=JSON.parse(document.getElementById(svg.id+'-data').textContent);
  var tip=box.querySelector('.tip'), cross=svg.querySelector('.cross');
  function fmt(u){return u>=1000?(u/1000).toFixed(2)+' mA':u.toFixed(1)+' uA';}
  svg.addEventListener('mousemove',function(e){var r=svg.getBoundingClientRect(), sx=(e.clientX-r.left)*d.w/r.width;
    var t=(sx-d.l)/(d.w-d.l-d.r)*d.tmax; if(t<0||t>d.tmax){tip.style.display='none';cross.setAttribute('visibility','hidden');return;}
    var lo=0,hi=d.t.length-1; while(lo<hi){var mid=(lo+hi)>>1; if(d.t[mid]<t) lo=mid+1; else hi=mid;}
    cross.setAttribute('x1',sx);cross.setAttribute('x2',sx);cross.setAttribute('visibility','visible');
    tip.innerHTML='<b>'+d.t[lo].toFixed(2)+' s</b><br>avg '+fmt(d.a[lo])+'<br>peak '+fmt(d.p[lo])+'<br>DTR '+(d.d[lo]?'high':'low');
    tip.style.display='block'; var px=e.clientX-box.getBoundingClientRect().left; tip.style.left=Math.min(px+12,box.clientWidth-150)+'px'; tip.style.top='12px';});
  svg.addEventListener('mouseleave',function(){tip.style.display='none';cross.setAttribute('visibility','hidden');});
});
</script></main><footer><b>OptimPy</b> &middot; cellular IoT power profiling &middot; Fibocom MQ771 / LE270 &middot; Nordic PPK2</footer></body></html>""")  # hover script (crosshair + tooltip)
    path = os.path.join(run_dir, f"{prefix}_report.html")  # output file: <usecase>_<datetime>_report.html
    with open(path, "w", encoding="utf-8") as fh:  # write it
        page = "\n".join(out)  # whole page
        parts = page.split("<h2>")  # every <h2> starts a section
        page = parts[0] + "".join(("</section>" if i else "") + "<section class='card'><h2>" + part for i, part in enumerate(parts[1:]))  # wrap sections in cards
        page = page.replace("<script>\ndocument", "</section><script>\ndocument", 1)  # close the last card before the script
        fh.write(page)  # write it
    return path  # path for the caller (opened in the browser)
