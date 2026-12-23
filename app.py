"""Lokale server voor het prestatiedashboard (hardlopen).

Start met:  python app.py   (of dubbelklik start_dashboard.bat)
Open daarna http://localhost:8765

Alle data voor het dashboard komt uit build_payload(); dat maakt het later eenvoudig om er
een statische (versleutelde) build van te maken voor hosting.
"""
import datetime as dt
import json
import os
import statistics
import sys
import threading
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import analysis
import insights
import metrics as M
import projection as P
import store
from intervals_client import IntervalsError

PORT = int(os.environ.get("HS_PORT", "8765"))
HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")
import paths  # noqa: E402



# --------------------------------------------------------------------------- tijden
def parse_time(s):
    try:
        parts = [float(p) for p in str(s).strip().split(":") if p != ""]
    except ValueError:
        return None
    if not parts:
        return None
    secs = 0
    for p in parts:
        secs = secs * 60 + p
    return secs if len(parts) > 1 else parts[0] * 60


def fmt_time(s):
    if s is None:
        return None
    s = int(round(s))
    h, r = divmod(s, 3600)
    m, s = divmod(r, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


SETTINGS_PATH = os.path.join(paths.BASE, "settings.json")
DEFAULT_START = "2026-12-14"  # begin van het Garmin Run Coach-plan
HISTORY_WEEKS = 52            # zo ver terug kan de startdatum; het dashboard filtert vanaf de gekozen datum
RECOVERY_WEEKS = 12           # Herstel toont altijd de laatste 12 weken (los van de startdatum)
OBSOLETE = ("hr_zones", "run_days", "long_days", "week_days", "plan_start", "home")  # van het oude trainingsplan


def load_settings():
    if os.path.exists(SETTINGS_PATH):
        with open(SETTINGS_PATH, encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_settings(body):
    s = {k: v for k, v in load_settings().items() if k not in OBSOLETE}
    if body.get("start_date"):
        try:
            d = dt.date.fromisoformat(str(body["start_date"]))
        except ValueError:
            raise ValueError("Ongeldige startdatum.")
        if not dt.date.today() - dt.timedelta(weeks=HISTORY_WEEKS) <= d <= dt.date.today():
            raise ValueError("Kies een startdatum binnen het afgelopen jaar.")
        s["start_date"] = d.isoformat()
    if body.get("mobility_add") or body.get("mobility_remove"):  # tabblad Kracht & yoga: logboek van sessies
        log = list((s.get("mobility") or {}).get("log") or [])
        for e in body.get("mobility_add") or []:
            log.append(_mobility_entry(e))
        rm = body.get("mobility_remove")
        if rm:  # {"date": ..., "at": ...}: precies die sessie weghalen
            log = [e for e in log if not (e.get("date") == rm.get("date") and e.get("at") == rm.get("at"))]
        seen, uniq = set(), []
        for e in sorted(log, key=lambda e: (e["date"], e.get("at") or "")):  # dubbele (opnieuw verstuurde) sessies weg
            k = (e["date"], e.get("at"))
            if k not in seen:
                seen.add(k)
                uniq.append(e)
        s["mobility"] = {"log": uniq[-400:]}
    with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
        json.dump(s, f, indent=2)
    return s


def start_date(settings, coach):
    """Vanaf wanneer het dashboard prestaties toont: eigen keuze, anders het begin van het Coach-plan."""
    return settings.get("start_date") or (coach.get("plan") or {}).get("start") or DEFAULT_START


def _mobility_entry(e):
    """Eén gedane sessie (yoga/kracht) controleren en opschonen."""
    if not isinstance(e, dict):
        raise ValueError("Ongeldige sessie.")
    try:
        date = dt.date.fromisoformat(str(e.get("date"))).isoformat()
    except ValueError:
        raise ValueError("Ongeldige datum voor de sessie.")
    if e.get("type") not in ("yoga", "kracht", "beide"):
        raise ValueError("Kies yoga, kracht of beide.")
    feel = e.get("feel") if e.get("feel") in ("zwaar", "goed", "makkelijk") else "goed"
    try:
        minutes = max(1, min(120, int(e.get("min") or 0)))
    except (TypeError, ValueError):
        minutes = 1
    out = {"date": date, "type": e["type"], "len": e.get("len") if e.get("len") in ("kort", "middel", "lang") else "middel",
           "min": minutes, "feel": feel, "at": str(e.get("at") or "")[:32]}
    for k in ("fk", "fy"):  # fase kracht / yoga tijdens de sessie
        if isinstance(e.get(k), int):
            out[k] = e[k]
    return out




# Garmin deelt de belasting van een training in naar het 'Training Effect'-label (benadering van Garmins eigen verdeling)
BALANCE_CAT = {"RECOVERY": "low", "BASE": "low", "AEROBIC_BASE": "low", "TEMPO": "high", "LACTATE_THRESHOLD": "high",
               "THRESHOLD": "high", "VO2MAX": "high", "ANAEROBIC_CAPACITY": "ana", "ANAEROBIC": "ana", "SPEED": "ana", "SPRINT": "ana"}
BALANCE_NAMES = {"low": "Laag aeroob", "high": "Hoog aeroob", "ana": "Anaeroob"}
FOCUS_NL = {"AEROBIC_LOW_SHORTAGE": "Tekort laag aeroob", "AEROBIC_HIGH_SHORTAGE": "Tekort hoog aeroob",
            "ANAEROBIC_SHORTAGE": "Tekort anaeroob", "BALANCED": "In balans", "AEROBIC_LOW_FOCUS": "Focus laag aeroob",
            "AEROBIC_HIGH_FOCUS": "Focus hoog aeroob", "ANAEROBIC_FOCUS": "Focus anaeroob", "NO_BALANCE": "Nog geen balans"}


def garmin_load_split(data):
    """Garmins eigen verdeling per training (laag/hoog aeroob, anaeroob), teruggerekend uit de dagelijkse 4-weekse totalen.

    Een training telt 28 dagen mee. Wat er op dag d bij kwam = verandering van het totaal + wat er die dag uitviel
    (de verdeling van dag d-28). Lukt dat niet (geen dagwaarden), dan telt de hele belasting bij de soort van het label.
    Geeft {activiteit-start: {"low", "high", "ana"}}."""
    gd = data.get("garmin_daily") or {}
    keys = ("load_aerobic_low", "load_aerobic_high", "load_anaerobic")
    tot = {k: [gd[k][x] or 0 for x in keys] for k in gd if all(gd[k].get(x) is not None for x in keys)}
    acts = {}
    for a in data.get("garmin_activities") or []:
        if a.get("garmin_load"):
            acts.setdefault(a["start"][:10], []).append(a)
    added, out = {}, {}  # added[dag] = [laag, hoog, ana] die op die dag bij kwam

    def by_label(a):
        cat = next((c for lab, c in BALANCE_CAT.items() if lab in (a.get("te_label") or "")), "low")
        return {"low": 0, "high": 0, "ana": 0, cat: a["garmin_load"]}

    for day in sorted(set(tot) | set(acts)):
        d = dt.date.fromisoformat(day)
        prev, old = (d - dt.timedelta(days=1)).isoformat(), (d - dt.timedelta(days=28)).isoformat()
        todays = acts.get(day, [])
        if day in tot and prev in tot:
            drop = added.get(old) or [sum(by_label(a)[c] for a in acts.get(old, [])) for c in ("low", "high", "ana")]
            add = [tot[day][i] - tot[prev][i] + drop[i] for i in range(3)]
        else:
            add = None
        load = sum(a["garmin_load"] for a in todays)
        if add is None or not load or sum(max(0, x) for x in add) < 0.5 * load:
            split = [by_label(a) for a in todays]  # geen bruikbare dagwaarden: op label
        else:
            ana = min(max(0.0, add[2]), load)
            aer = "low" if add[0] >= add[1] else "high"
            split = [{"low": 0, "high": 0, "ana": ana * a["garmin_load"] / load, aer: (load - ana) * a["garmin_load"] / load}
                     for a in todays]
        added[day] = [sum(x[c] for x in split) for c in ("low", "high", "ana")] if todays else [0, 0, 0]
        for a, x in zip(todays, split):
            out[a["start"]] = x
    return out


def load_balance(data, daily, today):
    """Garmins 4-weekse trainingsbalans (laag aeroob / hoog aeroob / anaeroob) met doelbereik, plus de verdeling per week."""
    g = next((d for d in reversed(daily) if d.get("load_aerobic_low") is not None), None)
    if not g:
        return None
    cats = {}
    for k, key in (("low", "load_aerobic_low"), ("high", "load_aerobic_high"), ("ana", "load_anaerobic")):
        v = g.get(key)
        lo, hi = ((g.get("load_targets") or {}).get(k) or [None, None])
        status = None if v is None or lo is None else "short" if v < lo else "over" if v > hi else "ok"
        cats[k] = {"name": BALANCE_NAMES[k], "value": round(v) if v is not None else None, "min": lo, "max": hi, "status": status}
    ws0 = M.week_start(today) - dt.timedelta(weeks=3)
    weeks = []
    for i in range(4):
        ws = ws0 + dt.timedelta(weeks=i)
        lab, rng = M.week_label(ws)
        weeks.append({"week": ws.isoformat(), "label": lab, "range": rng, "low": 0, "high": 0, "ana": 0, "acts": []})
    split = garmin_load_split(data)
    for a in data.get("garmin_activities") or []:
        day = dt.date.fromisoformat(a["start"][:10])
        i = (day - ws0).days // 7
        if not 0 <= i < 4 or not a.get("garmin_load"):
            continue
        sp = split.get(a["start"]) or {}
        for k in ("low", "high", "ana"):
            weeks[i][k] += sp.get(k, 0)
        weeks[i]["acts"].append({"date": day.isoformat(), "label": a.get("te_label"), "load": round(a["garmin_load"]),
                                 **{k: round(sp.get(k, 0)) for k in ("low", "high", "ana")}})
    for w in weeks:
        for k in ("low", "high", "ana"):
            w[k] = round(w[k])
    return {"date": g["date"], "focus": g.get("load_focus"), "focus_nl": FOCUS_NL.get(g.get("load_focus") or "", g.get("load_focus")),
            "cats": cats, "weeks": weeks}



# --------------------------------------------------------------------------- helpers
def last(rows, key):
    return next((r[key] for r in reversed(rows) if r.get(key) is not None), None)


def weekly_from_daily(daily, key, weeks, agg=statistics.mean):
    """Daggegevens samenvatten per week (voor sparklines en weekgrafieken)."""
    by = {}
    for d in daily:
        if d.get(key) is None:
            continue
        ws = M.week_start(dt.date.fromisoformat(d["date"])).isoformat()
        by.setdefault(ws, []).append(d[key])
    return [round(agg(by[w["week"]]), 2) if w["week"] in by else None for w in weeks]


def sel(rows, keys):
    return [{k: r.get(k) for k in keys} for r in rows]


# --------------------------------------------------------------------------- payload
def hr_pace_series(runs, ctx, floors, today, ref=145, weeks=26):
    """Tempo bij een vaste hartslag uit rustige, gelijkmatige duurlopen (aerobe vorm).

    Per run: gemiddeld tempo (met hellingcorrectie) en hartslag na de eerste 5 minuten, omgerekend naar
    `ref` bpm. Omrekening via Daniels: zuurstofverbruik boven rust (VO2 - 3,5) schaalt met de hartslagreserve,
    het tempo volgt uit de VO2-curve (dus minder dan evenredig met de hartslag). Alleen runs dicht bij die
    hartslag: verder terugrekenen is onbetrouwbaar.

    Vermoeid (telt niet mee in de trend): de dag na een zware training, of tot 3 dagen na een zeer zware
    (Training Effect aeroob >= 4,5): daarna is de hartslag bij rustig tempo vaak nog verhoogd.
    """
    rest = ctx["rest_hr"]
    top = (floors[2] - 1) if floors and len(floors) > 2 else ref + 2  # bovengrens Z2
    hard = {}  # datum -> (zwaarte, omschrijving) van de zwaarste training die dag
    for r in runs:
        te, ana = r.get("te_aerobic") or 0, r.get("te_anaerobic") or 0
        lvl = 2 if te >= 4.5 else 1 if te >= 3.8 or ana >= 2.0 else 0
        if lvl and lvl >= hard.get(r["date"], (0,))[0]:
            hard[r["date"]] = (lvl, f"{r['name']} (TE {te:.1f})")
    cutoff = (today - dt.timedelta(weeks=weeks)).isoformat()
    pts = []
    for r in runs:
        hr, v = r.get("steady_hr"), r.get("steady_v")
        if r["date"] < cutoff or not (r.get("steady") and hr and v and r["minutes"] >= 20) or not ref - 15 <= hr <= top + 7:
            continue
        day, tired = dt.date.fromisoformat(r["date"]), None
        for n in (1, 2, 3):
            h = hard.get((day - dt.timedelta(days=n)).isoformat())
            if h and (n == 1 or h[0] == 2):
                tired = f"{'De dag' if n == 1 else f'{n} dagen'} na {h[1]}"
                break
        vo2_ref = 3.5 + (M.vo2_at_speed(v * 60) - 3.5) * (ref - rest) / (hr - rest)
        pts.append({"id": r["id"], "date": r["date"], "name": r["name"], "km": r["km"], "hr": round(hr),
                    "pace": round(1000 / v), "at_ref": round(60000 / M.speed_for_vo2(vo2_ref)),
                    "tired": tired})
    pts.sort(key=lambda x: x["date"])
    fresh = []
    for p in pts:  # lopende mediaan van de laatste 4 runs die niet na een zware dag vielen
        if not p["tired"]:
            fresh.append(p["at_ref"])
        p["trend"] = round(statistics.median(fresh[-4:])) if fresh else None
    return {"ref": ref, "z2_top": top, "points": pts} if len(pts) >= 2 else None

PHASE_NL = {"BASE": "Basis", "BUILD": "Opbouw", "PEAK": "Piek", "TAPER": "Taper", "TARGET_EVENT_DAY": "Wedstrijddag"}


def coach_for_runs(runs, coach_days, plan_start=None):
    """Koppel een run aan de Coach-training van die dag (naam bevat de titel, anders de langste run die dag).

    Runs uit het plan van vóór het bewaren (Garmin geeft voorbije trainingen niet terug): een rustige training met één
    hartslagdoel (Basis, Lange afstand) krijgt het doel van dezelfde Coach-training op een andere dag, gemarkeerd als afgeleid."""
    out = {}
    by_date = {}
    for r in runs:
        by_date.setdefault(r["date"], []).append(r)
    templates = {}
    for date, cw in sorted(coach_days.items()):
        steps = cw.get("steps") or []
        if not cw.get("rest") and cw.get("title") and len(steps) == 1 and steps[0].get("hr"):
            templates[cw["title"].lower()] = {**cw, "derived": date}
    for date, rs in by_date.items():
        cw = coach_days.get(date)
        if (not cw or not cw.get("steps")) and plan_start and date >= plan_start:
            for r in rs:  # naam "... - Basis" = Coach-training van die dag
                t = next((templates[k] for k in templates if (r.get("name") or "").lower().endswith(" - " + k)), None)
                if t:
                    out[r["id"]] = t
            continue
        if not cw or cw.get("rest") or not cw.get("steps"):
            continue
        title = (cw.get("title") or "").lower()
        r = next((x for x in rs if title and title in (x.get("name") or "").lower()), None) or max(rs, key=lambda x: x["minutes"])
        out[r["id"]] = cw
    return out


def coach_overview(coach, today):
    """Vandaag en de komende dagen uit Garmin Run Coach, plus de fase."""
    plan, days = coach.get("plan") or {}, coach.get("days") or {}
    if not plan:
        return None
    ph = next((p for p in plan.get("phases") or [] if p["start"] <= today.isoformat() <= p["end"]), None)
    upcoming = [{"date": d, **{k: v for k, v in w.items() if k != "uuid"}} for d, w in sorted(days.items()) if d >= today.isoformat()]
    end = plan.get("end")
    return {"name": plan.get("name"), "start": plan.get("start"), "end": end,
            "days_to": (dt.date.fromisoformat(end) - today).days if end else None,
            "week": (today - dt.date.fromisoformat(plan["start"])).days // 7 + 1 if plan.get("start") else None,
            "weeks": ((dt.date.fromisoformat(end) - dt.date.fromisoformat(plan["start"])).days + 6) // 7 if end and plan.get("start") else None,
            "phase": PHASE_NL.get((ph or {}).get("phase"), (ph or {}).get("phase")), "phase_end": (ph or {}).get("end"),
            "phases": [{**p, "name": PHASE_NL.get(p["phase"], p["phase"])} for p in plan.get("phases") or []],
            "today": next((u for u in upcoming if u["date"] == today.isoformat()), None),
            "upcoming": upcoming[:8], "fetched": coach.get("fetched")}


def floor_rows(fl, max_hr, names=("Opwarmen", "Rustig", "Aeroob", "Drempel", "Maximaal")):
    rows = []
    for i, f in enumerate(fl):
        last_zone = i + 1 >= len(fl)
        to = max_hr if last_zone else fl[i + 1] - 1
        hi_pct = 100 if last_zone else round(fl[i + 1] / max_hr * 100)
        rows.append({"name": names[i] if i < len(names) else f"Zone {i + 1}", "from": f or None, "to": to,
                     "pct": f"{round(f / max_hr * 100)}–{hi_pct}%" if f else f"< {hi_pct}%"})
    return rows


def build_payload(km_override=None):
    data = store.load()
    if not data:
        store.sync()
        data = store.load()
    today = dt.date.today()
    settings = load_settings()
    coach = data.get("coach") or {}
    A = M.build(data)
    runs, all_weeks, daily, ctx = A["runs"], A["run_weeks"], A["daily"], A["ctx"]
    snaps = data.get("garmin_snapshots") or []
    snap = snaps[-1] if snaps else {}

    # Prestatieniveau (VDOT "nu", voorspellingen, tempo's): alleen data vanaf de startdatum telt mee.
    # De kalibratie van hartslag naar VDOT (uit al je inspanningen) blijft wel gelden.
    start_dt = start_date(settings, coach)
    start_week = M.week_start(dt.date.fromisoformat(start_dt)).isoformat()
    since_runs = [r for r in runs if r["date"] >= start_dt]
    best_recent = P.recent_best(since_runs, today)
    tr = P.trend([{**w, "n": w["runs"]} for w in all_weeks if w["week"] >= start_week], today,
                 anchor=best_recent["value"] if best_recent else None)
    if tr:  # voorbije weken met dezelfde bodem als "nu": je beste inspanning (sinds de startdatum) tot en met die week
        for f in tr["fit"]:
            end = dt.date.fromisoformat(f["week"]) + dt.timedelta(days=6)
            b = P.recent_best([r for r in since_runs if r["date"] <= end.isoformat()], min(end, today))
            if b and b["value"] > f["fit"]:
                f["fit"] = round(b["value"], 2)
    floors = ctx.get("hr_floors")
    rs = next((x for x in data["athlete"].get("sportSettings", []) if "Run" in (x.get("types") or [])), {})
    if floors:
        hr_rows = floor_rows(floors, ctx["max_hr"])
    else:  # nog geen Garmin-zones: die van intervals.icu
        hr_rows, prev = [], None
        for name, b in zip(rs.get("hr_zone_names") or [], rs.get("hr_zones") or []):
            hr_rows.append({"name": name, "from": prev + 1 if prev else None, "to": b, "pct": None})
            prev = b
    data_weeks = sum(1 for w in all_weeks if w["runs"])
    n_hard = sum(1 for r in runs if r["vdot_race"])
    rel, rel_text = P.reliability(data_weeks, n_hard)
    avg_km = statistics.mean(w["km"] for w in all_weeks[-4:]) if all_weeks else 0
    longest = max([w["longest"] or 0 for w in all_weeks[-6:]] or [0])

    hist = (M.week_start(today) - dt.timedelta(weeks=HISTORY_WEEKS - 1)).isoformat()
    rec_start = (M.week_start(today) - dt.timedelta(weeks=RECOVERY_WEEKS - 1)).isoformat()
    weeks = [w for w in all_weeks if w["week"] >= hist]
    wl = [{"week": w["week"], "label": w["label"], "range": w["range"]} for w in weeks]
    hist_runs = [r for r in runs if r["date"] >= hist]

    # ---------------- Prestaties
    perf = {"reliability": {"level": rel, "text": rel_text, "weeks": data_weeks, "hard_efforts": n_hard,
                            "calibration": A["calibration"]}}
    model_now = {}
    if tr:
        band0 = tr["at"](0)[1]
        preds = {0: P.predictions(tr["now"], band0, avg_km, longest)}
        for h in P.HORIZONS:
            v, b = tr["at"](h)
            preds[h] = P.predictions(v, b, avg_km, longest)
        model_now = {k: preds[0][k]["time"] for k in M.RACE_DISTANCES}
        garmin_race = snap.get("race") or {}
        table = []
        for k in M.RACE_DISTANCES:
            row = {"key": k, "label": M.RACE_LABELS[k], "penalty": preds[0][k]["penalty"],
                   "garmin": fmt_time(garmin_race.get(k)) if garmin_race.get(k) else None}
            for h, p in preds.items():
                row[f"h{h}"] = {"time": fmt_time(p[k]["time"]), "lo": fmt_time(p[k]["lo"]), "hi": fmt_time(p[k]["hi"]),
                                "pace": fmt_time(p[k]["pace"])}
            table.append(row)
        proj = []
        for h in range(0, 13):
            v, b = tr["at"](h)
            ws = M.week_start(today) + dt.timedelta(weeks=h)
            lab, rng = M.week_label(ws)
            proj.append({"week": ws.isoformat(), "label": lab, "range": rng,
                         "v": round(v, 2), "lo": round(v - b, 2), "hi": round(v + b, 2)})
        perf.update({
            "vdot": {"now": round(tr["now"], 1), "band": round(band0, 1),
                     "fit_now": round(tr["fit_now"], 1), "anchored": tr["anchored"], "best_recent": best_recent,
                     "slope_month": round(tr["slope"] * 4.35, 2), "raw_slope_month": round(tr["raw_slope"] * 4.35, 2)},
            "predictions": table, "projection": proj, "trend_fit": tr["fit"],
        })
    this_week = M.week_start(today).isoformat()  # lopende week: voorlopig (nog niet alle runs gedaan)
    perf["weeks"] = [{**l, "vdot": w["vdot"], "src": w["vdot_src"], "prov": l["week"] == this_week} for l, w in zip(wl, weeks)]
    perf["vo2max_weeks"] = weekly_from_daily(daily, "vo2max", weeks, max)
    perf["vo2max_days"] = [{"date": d["date"], "v": d["vo2max"]} for d in daily if d["date"] >= hist and d.get("vo2max")]
    perf["hr_pace"] = hr_pace_series(runs, ctx, floors, today, weeks=HISTORY_WEEKS)
    perf["vo2max"] = last(daily, "vo2max")
    perf["garmin"] = {k: snap.get(k) for k in ("lt_hr", "lt_pace_s", "endurance", "endurance_class", "hill",
                                               "hill_strength", "hill_endurance")}
    perf["garmin"]["lt_pace"] = fmt_time(snap.get("lt_pace_s")) if snap.get("lt_pace_s") else None
    perf["garmin"]["endurance_hist"] = snap.get("endurance_hist") or []
    perf["garmin"]["lt_hist"] = snap.get("lt_hist") or []
    perf["garmin_race_hist"] = [{"date": s["date"], **{k: s.get("race", {}).get(k) for k in M.RACE_DISTANCES}}
                                for s in snaps if s.get("race")]

    # ---------------- Training
    km = km_override if km_override is not None else round(avg_km)
    sc = P.scenario(12, runs, daily, all_weeks, km)
    if tr:
        v12 = sc["vdot"][-1] if sc["vdot"] else tr["at"](12)[0]
        long_est = max(longest, min(0.3 * km, 35))
        sc["basis"] = "model" if sc["vdot"] else "trend"
        sc["long_est"] = round(long_est, 1)
        sc["times"] = {k: fmt_time(M.race_time(v12, d) * (1 + P.endurance_penalty(d, km, long_est)))
                       for k, d in M.RACE_DISTANCES.items()}
    sc["ctl_weeks"] = [{"label": M.week_label(M.week_start(today) + dt.timedelta(weeks=i + 1))[0], "ctl": c}
                       for i, c in enumerate(sc["ctl"])]
    latest_g = next((d for d in reversed(daily) if d.get("training_status") or d.get("load_focus")), {})
    training = {
        "weeks": [{**l, **{k: w[k] for k in ("km", "hours", "runs", "load", "longest", "elev", "trimp", "z_low", "z_mid",
                                                "z_high", "pz_low", "pz_mid", "pz_high", "z7", "pz7", "te_aerobic", "te_anaerobic", "rpe")}}
                  for l, w in zip(wl, weeks)],
        "load": sel([d for d in daily if d["date"] >= hist and d.get("ctl") is not None],
                    ("date", "ctl", "atl", "tsb", "load_acute", "load_chronic", "acwr")),
        "te_runs": [{"date": r["date"], "name": r["name"], "a": r["te_aerobic"], "an": r["te_anaerobic"], "label": r["te_label"]}
                    for r in hist_runs if r.get("te_aerobic") is not None],
        "rpe_runs": [{"date": r["date"], "name": r["name"], "rpe": r["rpe"], "load": r["load"]}
                     for r in hist_runs if r.get("rpe") and r.get("load")],
        "status": {k: latest_g.get(k) for k in ("training_status", "load_focus", "acwr", "load_aerobic_low",
                                                 "load_aerobic_high", "load_anaerobic")},
        "scenario": sc,
        "load_balance": load_balance(data, daily, today),
    }

    # ---------------- Herstel (altijd de laatste 12 weken)
    rec_keys = ("date", "hrv", "hrv_base_lo", "hrv_base_hi", "hrv_status", "rhr", "sleep_h", "sleep_score", "sleep_deep_h",
                "sleep_rem_h", "sleep_light_h", "sleep_awake_h", "readiness", "readiness_level", "readiness_time", "bb_now", "bb_now_time", "bb_high", "bb_low",
                "bb_wake", "stress_avg", "steps", "respiration", "recovery_time_h")
    recovery = {
        "days": sel([d for d in daily if d["date"] >= rec_start], rec_keys),
        "today": {k: last(daily[-3:], k) for k in rec_keys if k != "date"},
        "hrr_runs": [{"date": r["date"], "hrr": r["hrr60"]} for r in runs if r["date"] >= rec_start and r.get("hrr60")],
        "averages": {k: (round(statistics.mean(v), 1) if (v := [d[k] for d in daily[-28:] if d.get(k) is not None]) else None)
                     for k in ("hrv", "rhr", "sleep_h", "sleep_score", "readiness", "bb_high", "stress_avg", "steps")},
    }

    # ---------------- Zones (Garmin-hartslagzones; tempozones uit Garmin-drempel of het model)
    tp_int = rs.get("threshold_pace")
    t_model = M.training_paces(tr["now"])["T"]["from"] if tr else None
    t_garmin = snap.get("lt_pace_s")
    sources = {"intervals": 1000 / tp_int if tp_int else None, "garmin": t_garmin, "model": t_model}
    bounds = rs.get("pace_zones") or [77.5, 87.7, 94.3, 100, 103.4, 111.5, 999]

    def pace_zone_rows(t_s):
        if not t_s or not rs.get("pace_zones"):
            return []
        speed = 1000 / t_s
        out, lo = [], 0
        for name, hi in zip(rs.get("pace_zone_names") or [], rs["pace_zones"]):
            out.append({"name": name, "lo_pct": lo, "hi_pct": hi if hi < 900 else None,
                        "slow": fmt_time(1000 / (speed * lo / 100)) if lo else None,
                        "fast": fmt_time(1000 / (speed * hi / 100)) if hi < 900 else None})
            lo = hi
        return out

    fitmap = {f["week"]: f["fit"] for f in (tr["fit"] if tr else [])}
    g_hist = {}
    for x in snap.get("lt_hist") or []:
        g_hist[M.week_start(dt.date.fromisoformat(x["date"])).isoformat()] = x["pace_s"]
    zhist = [{"week": l["week"], "label": l["label"], "range": l["range"], "garmin": g_hist.get(l["week"]),
              "model": round(M.training_paces(fitmap[l["week"]])["T"]["from"]) if l["week"] in fitmap else None}
             for l in wl]
    if tr and zhist:  # laatste week: gebruik "nu" (incl. beste recente inspanning)
        zhist[-1]["model"] = round(t_model)
    dp = lambda v: {k: {**x, "from": fmt_time(x["from"]), "to": fmt_time(x["to"]) if x["to"] else None}
                    for k, x in M.training_paces(v).items()}

    def secs_pct(tot):
        return [round(t) for t in tot] if tot and sum(tot) else None

    # Tijd per zone per run: de browser telt op vanaf de gekozen startdatum
    zone_runs = [{"date": r["date"], "hr": secs_pct(r.get("zones")),
                  "model": secs_pct(M.pace_zone_time([r["id"]], t_model, bounds)) if t_model else None,
                  "garmin": secs_pct(M.pace_zone_time([r["id"]], t_garmin, bounds)) if t_garmin else None}
                 for r in hist_runs]
    zones = {
        "hr_zones": hr_rows, "zone_runs": zone_runs,
        "sources": {k: fmt_time(v) if v else None for k, v in sources.items()},
        "sources_s": {k: round(v) if v else None for k, v in sources.items()},
        "garmin_lt_hr": snap.get("lt_hr"), "lthr": ctx.get("lthr"), "max_hr": ctx["max_hr"],
        "hr_source": ctx.get("hr_source"), "hr_method": ctx.get("hr_method"), "rest_hr": round(ctx["rest_hr"]),
        "pace_zones": {k: pace_zone_rows(v) for k, v in sources.items()},
        "daniels_now": dp(tr["now"]) if tr else None,
        "daniels_12": dp(tr["at"](12)[0]) if tr else None,
        "vdot_now": round(tr["now"], 1) if tr else None, "vdot_12": round(tr["at"](12)[0], 1) if tr else None,
        "history": zhist,
        "easy_label": "Z1–Z3" if floors else "Z1–Z2",
    }
    # Tempoverdeling per week in Training: met de model-drempel (niet intervals.icu)
    for w in training["weeks"]:
        ids = [r["id"] for r in hist_runs if M.week_start(dt.date.fromisoformat(r["date"])).isoformat() == w["week"]]
        tot = M.pace_zone_time(ids, t_model, bounds) if ids and t_model else None
        w["pz7"] = [round(t / sum(tot) * 100) for t in tot] if tot and sum(tot) else None

    # ---------------- Analyse per run (met de Coach-doelen als die er zijn)
    tp_now = M.training_paces(tr["now"]) if tr else None
    paces = {"E_fast": tp_now["E"]["from"], "E_slow": tp_now["E"]["to"], "M": tp_now["M"]["from"],
             "T": tp_now["T"]["from"], "I": tp_now["I"]["from"], "R": tp_now["R"]["from"]} if tp_now else None
    daily_by = {x["date"]: x for x in daily}
    coach_runs = coach_for_runs(runs, coach.get("days") or {}, (coach.get("plan") or {}).get("start"))
    analyses = {}
    if hr_rows:
        for r in runs:
            analyses[r["id"]] = analysis.analyze_session(r, runs, daily_by, hr_rows, paces, coach_runs.get(r["id"]))

    # ---------------- Overzicht
    zl = ("Z1–Z3", "Z4", hr_rows[3]["from"]) if floors and len(hr_rows) >= 4 else ("Z1–Z2", "Z3", None)
    since = [w for w in all_weeks if w["week"] >= M.week_start(dt.date.fromisoformat(start_dt)).isoformat()]
    hp = perf["hr_pace"]
    ins = insights.build(since or all_weeks[-1:], [r for r in runs if r["date"] >= start_dt], tr,
                         [p for p in (hp or {}).get("points", []) if p["date"] >= start_dt], (hp or {}).get("ref"),
                         data_weeks, daily, snap, model_now, zl)
    overview = {
        "readiness": {"value": last(daily[-3:], "readiness"), "level": last(daily[-3:], "readiness_level")},
        "hrv": last(daily[-3:], "hrv"),
        "ctl_days": [{"date": d["date"], "v": d["ctl"]} for d in daily if d["date"] >= hist and d.get("ctl") is not None],
        "insights": ins,
        "coach": coach_overview(coach, today),
        "last_session": ({"id": runs[-1]["id"], "name": runs[-1]["name"], "date": runs[-1]["date"],
                          "km": runs[-1]["km"], "minutes": runs[-1]["minutes"], "pace": fmt_time(runs[-1]["pace_s_km"]),
                          "avg_hr": runs[-1]["avg_hr"], "te": runs[-1]["te_aerobic"], "te_label": runs[-1]["te_label"],
                          **analyses[runs[-1]["id"]]} if runs and runs[-1]["id"] in analyses else None),
    }

    activities = [{k: r[k] for k in ("id", "date", "start", "name", "km", "minutes", "avg_hr", "max_hr", "pace_s_km",
                                      "gap_s_km", "load", "vdot_race", "vdot_hr_cal", "decoupling", "race",
                                      "rpe", "feel", "trimp", "elev", "hrr60", "te_aerobic", "te_anaerobic",
                                      "te_label", "intervals", "calories", "stamina_end")}
                  | {"efforts": [{"dist": D, "label": "Halve marathon" if D == 21097 else f"{D / 1000:g} km", "secs": round(e["time"]),
                                  "time": fmt_time(e["time"]), "pace": fmt_time(e["time"] / (D / 1000)), "vdot": e["vdot"], "hard": e["hard"]}
                                 for D, e in sorted(r["efforts"].items())],
                     "analysis": analyses.get(r["id"])}
                  for r in reversed(runs)]

    return {
        "today": today.isoformat(), "athlete": data["athlete"].get("name"), "meta": data["meta"],
        "garmin_linked": data.get("garmin_linked"), "mode": data["meta"].get("mode", "intervals"),
        "profile": paths.PROFILE, "ctx": ctx,
        "start_date": start_dt, "min_date": hist, "this_week": this_week,
        "overview": overview, "performance": perf, "training": training,
        "recovery": recovery, "zones": zones, "activities": activities, "labels": M.RACE_LABELS,
        "mobility": settings.get("mobility") or {"log": []},  # tabblad Kracht & yoga
    }



# --------------------------------------------------------------------------- http
class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _guard(self, fn):
        try:
            self._json(fn())
        except IntervalsError as e:
            self._json({"error": str(e)}, 502)
        except ValueError as e:
            self._json({"error": str(e)}, 400)
        except Exception as e:  # noqa: BLE001
            self._json({"error": f"{type(e).__name__}: {e}"}, 500)

    def do_GET(self):
        path, _, query = self.path.partition("?")
        q = urllib.parse.parse_qs(query)
        if path in ("/", "/index.html"):
            with open(os.path.join(STATIC, "index.html"), "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif path == "/kracht.js":
            with open(os.path.join(STATIC, "kracht.js"), "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/javascript; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif path == "/api/dashboard":
            km = float(q["km"][0]) if q.get("km") else None
            self._guard(lambda: build_payload(km))
        elif path == "/api/run":
            self._guard(lambda: M.run_detail((q.get("id") or [""])[0]))
        else:
            self.send_error(404)

    def do_POST(self):
        origin = self.headers.get("Origin")
        if origin and origin not in (f"http://localhost:{PORT}", f"http://127.0.0.1:{PORT}"):
            return self._json({"error": "Verboden origin"}, 403)
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        if self.path == "/api/sync":
            self._guard(store.sync)
        elif self.path == "/api/settings":
            self._guard(lambda: save_settings(body))
        else:
            self.send_error(404)


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    url = f"http://localhost:{PORT}"
    print(f"Prestatiedashboard draait op {url}  (Ctrl+C om te stoppen)")
    if "--no-browser" not in sys.argv:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
