"""Analyse per training, focuspunten voor techniek en een trainingssuggestie voor vandaag.

Alles is regelgebaseerd en werkt met de hartslagzones van het model (5 zones) en de
Daniels-trainingstempo's uit je huidige VDOT.
"""
import datetime as dt
import re
import statistics

import metrics as M
import store

TYPE_LABELS = {"herstel": "Herstelloop", "rustig": "Rustige duurloop", "lang": "Lange duurloop",
               "drempel": "Drempeltraining", "interval": "Intervaltraining"}
HARD_TYPES = ("drempel", "interval")
DAYS_NL = ["maandag", "dinsdag", "woensdag", "donderdag", "vrijdag", "zaterdag", "zondag"]


def mmss(s):
    if s is None:
        return "–"
    s = int(round(s))
    return f"{s // 60}:{s % 60:02d}"


# --------------------------------------------------------------------------- classificatie
def classify(r):
    """Welk soort training was dit? Op basis van naam, intervallen, Training Effect en duur."""
    name = (r.get("name") or "").lower()
    te = (r.get("te_label") or "").upper()
    if any(k in name for k in ("sprint", "interval", "vo2", "fartlek", "heuvel", "400", "800")) \
            or te in ("VO2MAX", "ANAEROBIC_CAPACITY", "SPRINT") or (r.get("te_anaerobic") or 0) >= 2:
        return "interval"
    if any(k in name for k in ("drempel", "threshold", "tempo")) or te == "LACTATE_THRESHOLD":
        return "drempel"
    if (r.get("minutes") or 0) >= 65 or (r.get("km") or 0) >= 12:
        return "lang"
    if (r.get("minutes") or 0) <= 35 and (r.get("te_aerobic") or 3) < 2.5:
        return "herstel"
    return "rustig"


def is_hard(r):
    return classify(r) in HARD_TYPES or (r.get("te_aerobic") or 0) >= 4


def zone_pct(r):
    z = r.get("zones") or []
    tot = sum(z) or 0
    return [round(x / tot * 100) for x in z] if tot else None


# --------------------------------------------------------------------------- analyse van één training
def analyze_session(r, runs, daily_by, zones, paces, coach=None):
    """zones: lijst {from,to,name} (Garmin, 5 zones); paces: Daniels-tempo's in s/km;
    coach: de Garmin Run Coach-training van die dag (doelen per stap), als die er is."""
    kind = classify(r)
    d = dt.date.fromisoformat(r["date"])
    zp = zone_pct(r) or []
    easy_pct = sum(zp[:2]) if zp else None
    z3, z4, z5 = (zp[2], zp[3], zp[4]) if len(zp) >= 5 else (None, None, None)
    splits = M.splits_per_km(store.streams(r["id"]))
    full = [s for s in splits if s["time"]]
    pacing = None
    if len(full) >= 4:
        h = len(full) // 2
        a = statistics.mean(s["time"] for s in full[:h])
        b = statistics.mean(s["time"] for s in full[h:])
        hr_a = statistics.mean(s["hr"] for s in full[:h] if s["hr"]) if any(s["hr"] for s in full[:h]) else None
        hr_b = statistics.mean(s["hr"] for s in full[h:] if s["hr"]) if any(s["hr"] for s in full[h:]) else None
        pacing = {"first": round(a), "second": round(b), "diff_pct": round((b / a - 1) * 100, 1),
                  "hr_first": round(hr_a) if hr_a else None, "hr_second": round(hr_b) if hr_b else None}

    prev = [x for x in runs if x["date"] < r["date"]]
    prev_day = [x for x in prev if x["date"] == (d - dt.timedelta(days=1)).isoformat()]
    hard_before = next((x for x in reversed(prev) if is_hard(x)), None)
    day = daily_by.get(r["date"], {})
    # Readiness vóór de training: laatste meting van die dag vóór de starttijd (anders de vorige dag)
    t0 = (r.get("start") or "")[11:16]
    before = [x for x in day.get("readiness_list") or [] if t0 and x.get("t") and x["t"] <= t0 and x.get("score") is not None]
    if before:
        ready, ready_t = before[-1]["score"], before[-1]["t"]
    elif day.get("readiness_list"):  # alleen metingen ná de training: vorige dag als benadering
        prev = daily_by.get((d - dt.timedelta(days=1)).isoformat(), {})
        ready, ready_t = prev.get("readiness"), None
    else:
        ready, ready_t = day.get("readiness"), day.get("readiness_time")
    ctx = {"readiness": ready, "readiness_time": ready_t, "sleep_h": day.get("sleep_h"), "hrv_status": day.get("hrv_status"),
           "acwr": day.get("acwr"),
           "prev_day": ({"name": prev_day[-1]["name"], "type": TYPE_LABELS[classify(prev_day[-1])],
                         "hard": is_hard(prev_day[-1])} if prev_day else None),
           "days_since_hard": (d - dt.date.fromisoformat(hard_before["date"])).days if hard_before else None,
           "temp_c": r.get("temp_c"), "humidity": r.get("humidity")}

    z2 = zones[1] if len(zones) > 1 else None
    cc = coach_check(r, coach) if coach else None
    # Rustige Coach-training: het doel van de Coach is de maat (bijv. 129–155 bpm), niet de Garmin-zone
    targets = [s["hr"] for s, _, _ in _flat((coach or {}).get("steps")) if s["kind"] in ("interval", "run") and s.get("hr")]
    if cc and kind in ("rustig", "lang", "herstel") and len({tuple(x) for x in targets}) == 1:
        z2 = {"from": targets[0][0], "to": targets[0][1], "name": "Coach"}
    tips, good = [], []
    tip = lambda tone, text: (good if tone == "good" else tips).append({"tone": tone, "text": text})

    # --- uitvoering t.o.v. het doel van dit type training
    efficiency = None
    if kind in ("rustig", "lang", "herstel") and easy_pct is not None and z2:
        st = store.streams(r["id"])
        hr, tm = st.get("heartrate") or [], st.get("time") or []
        top = z2["to"]
        samples = [(tm[i], hr[i]) for i in range(1, min(len(hr), len(tm))) if hr[i] and tm[i] >= 120]
        finish = None
        if samples and samples[-1][0] - samples[0][0] > 15 * 60:
            # Snel einde? Laatste 8 min duidelijk boven Z2 terwijl de rest rustig was
            end_t = samples[-1][0] - 8 * 60
            body = [h for t, h in samples if t < end_t]
            tail = [h for t, h in samples if t >= end_t]
            if body and tail and statistics.mean(tail) > top + 5 and statistics.mean(body) <= top + 2:
                finish = {"mins": 8, "hr": round(statistics.mean(tail)), "max": max(tail)}
                samples = [(t, h) for t, h in samples if t < end_t]
        tol = round(sum(1 for _, h in samples if h <= top + 3) / len(samples) * 100) if samples else easy_pct
        border = round(sum(1 for _, h in samples if top < h <= top + 3) / len(samples) * 100) if samples else 0
        part = " (los van de versnellingen aan het eind)" if finish else ""
        zname = "het Coach-doel" if z2.get("name") == "Coach" else "Z2"
        if tol >= 80:
            tip("good", f"Netjes rustig{part}: {tol}% in {zname} of maximaal 3 slagen erboven"
                        + (f" ({border}% net boven {top} bpm: grensgebied, voor je lichaam vrijwel hetzelfde)" if border >= 10 else "")
                        + f". Precies waar een {TYPE_LABELS[kind].lower()} voor is.")
        elif tol >= 65:
            tip("neutral", f"Grotendeels rustig{part}: {tol}% in {zname} of net erboven. Probeer het iets vaker onder {top} bpm te houden; "
                           f"een paar seconden per km langzamer is genoeg.")
        # Versnellingen (bijv. 6× 20 s) aan het eind horen bij de training: geen fout
        strides = next((m for m in (re.match(r"(\d+)x (\d+)s", x or "") for x in (r.get("intervals") or []))
                        if m and int(m.group(1)) >= 3 and int(m.group(2)) <= 40), None)
        if finish and strides:
            tip("good", f"Afgesloten met versnellingen ({strides.group(1)}× {strides.group(2)} s), zoals gepland. Die korte pieken "
                        f"(tot {finish['max']} bpm) horen erbij en verbeteren je loopeconomie; ze tellen niet als 'te hard'.")
        elif finish:
            tip("neutral", f"In de laatste {finish['mins']} min versnelde je (gem. {finish['hr']} bpm, max {finish['max']}). Prima als bewuste "
                           f"afsluiting, maar dat deel telt als Z3–Z4. Wil je de run helemaal rustig houden, blijf dan tot het eind onder {top} bpm.")
        # Efficiëntie: tempo per hartslag t.o.v. je eigen rustige runs van de laatste 6 weken (stijgt als je fitter wordt)
        ref = [x["ef"] for x in runs if x.get("ef") and x["date"] < r["date"] and classify(x) in ("rustig", "lang", "herstel")
               and (d - dt.date.fromisoformat(x["date"])).days <= 42]
        if r.get("ef") and len(ref) >= 3:
            pct = round((r["ef"] / statistics.median(ref) - 1) * 100, 1)
            efficiency = {"pct": pct, "n": len(ref)}
            if pct >= 1:
                tip("good", f"Efficiënt: {pct:+.1f}% meer tempo per hartslag dan je rustige runs van de laatste 6 weken. Je aerobe basis groeit.")
            elif pct <= -3:
                why = (" Logisch: gisteren deed je een zware training." if ctx["prev_day"] and ctx["prev_day"]["hard"]
                       else " Vaak vermoeidheid, warmte of weinig slaap; één run zegt weinig.")
                tip("neutral", f"Iets minder efficiënt dan normaal ({pct:+.1f}% tempo per hartslag).{why}")
        if tol < 65:
            tip("warn", f"Te zwaar voor een {TYPE_LABELS[kind].lower()}: maar {tol}% binnen {zname} (tot {top} bpm)"
                        f"{f', {z4 + z5}% in Z4–Z5' if (z4 or 0) + (z5 or 0) >= 5 else ''}. "
                        f"Beter: hartslag {z2['from']}–{z2['to']} bpm"
                        f"{f', tempo ~{mmss(paces['E_fast'])}–{mmss(paces['E_slow'])}/km' if paces else ''}. "
                        f"Je bouwt zo dezelfde aerobe basis op met veel minder vermoeidheid.")
    elif kind == "drempel" and zp:
        if (z4 or 0) + (z3 or 0) >= 40 and (z5 or 0) <= 15:
            tip("good", f"Goede drempelprikkel: {(z3 or 0) + (z4 or 0)}% in Z3–Z4 en niet te veel in Z5.")
        elif (z5 or 0) > 15:
            tip("warn", f"{z5}% in Z5: dat is harder dan drempel. Drempel is 'comfortabel hard', "
                        f"hartslag {zones[3]['from']}–{zones[3]['to']}"
                        f"{f', tempo ~{mmss(paces['T'])}/km' if paces else ''}.")
        else:
            tip("neutral", f"Weinig tijd op drempelintensiteit ({z4 or 0}% in Z4). Mik de blokken op "
                           f"{zones[3]['from']}–{zones[3]['to']} bpm.")
    elif kind == "interval" and zp:
        tip("neutral", f"Intervaltraining: {(z4 or 0) + (z5 or 0)}% in Z4–Z5. Hartslag loopt bij korte blokken achter; "
                       f"stuur de blokken op tempo (~{mmss(paces['I'])}/km) in plaats van op hartslag." if paces else
                       "Intervaltraining: stuur korte blokken op tempo, niet op hartslag.")

    if cc and not (z2 or {}).get("name") == "Coach":
        coach_tips(cc, tip)
    elif cc:  # rustige Coach-training: alleen melden als de duur flink afweek
        coach_tips({**cc, "steps": []}, tip)

    if pacing and kind in ("rustig", "lang", "drempel"):
        if pacing["diff_pct"] >= 3:
            tip("warn" if pacing["diff_pct"] >= 5 else "neutral", f"Te snel gestart: de tweede helft was {pacing['diff_pct']}% langzamer "
                        f"({mmss(pacing['first'])} → {mmss(pacing['second'])}/km). Begin 10–15 s/km rustiger.")
        elif pacing["diff_pct"] <= -2 and kind != "drempel":
            if (pacing["hr_second"] or 0) > (z2["to"] if z2 else 999):
                tip("neutral", f"Tweede helft sneller ({mmss(pacing['first'])} → {mmss(pacing['second'])}/km), maar je hartslag "
                               f"liep op naar {pacing['hr_second']}. Op een rustige run liever constant blijven.")
            else:
                tip("good", f"Mooi opgebouwd: tweede helft sneller ({mmss(pacing['second'])}/km) bij een rustige hartslag.")

    if r.get("decoupling") is not None and (r.get("minutes") or 0) >= 45:
        if r["decoupling"] <= 5:
            tip("good", f"Ontkoppeling {r['decoupling']}%: je hartslag bleef stabiel t.o.v. je tempo. Sterk uithoudingsvermogen.")
        else:
            tip("warn" if r["decoupling"] > 8 else "neutral", f"Ontkoppeling {r['decoupling']}%: je hartslag liep flink op t.o.v. je tempo. Begin rustiger, "
                        f"en drink bij runs > 75 min onderweg.")

    # --- omstandigheden
    if ctx["prev_day"] and ctx["prev_day"]["hard"] and (kind in HARD_TYPES or (r.get("te_aerobic") or 0) >= 4):
        tip("warn", f"Twee zware dagen achter elkaar (gisteren: {ctx['prev_day']['type'].lower()}). Na een zware training "
                    f"herstelt je lichaam pas na 36–48 uur. Plan er een rustige dag tussen.")
    if ctx["readiness"] is not None and ctx["readiness"] < 40 and (kind not in ("herstel", "rustig") or easy_pct is not None and easy_pct < 70):
        tip("warn", f"Training Readiness was {ctx['readiness']}: je lichaam was nog niet hersteld. Op zo'n dag levert "
                    f"een korte rustige run of rust meer op dan een stevige training.")
    if ctx["sleep_h"] and ctx["sleep_h"] < 6.5:
        tip("neutral", f"Je sliep {ctx['sleep_h']:.1f} uur. Dat verhoogt je hartslag bij hetzelfde tempo.")
    if r.get("pc_last") is not None:
        if r["pc_last"] <= -5:
            tip("neutral", f"Garmin Performance Condition zakte naar {r['pc_last']:+.0f} (start {r['pc_first']:+.0f}): je hartslag "
                           f"lag hoger dan verwacht bij dit tempo. Dat drukt de VO2max-schatting; meestal vermoeidheid.")
        elif r["pc_first"] is not None and r["pc_first"] >= 3:
            tip("good", f"Performance Condition {r['pc_first']:+.0f} bij de start: je was goed hersteld.")
    if r.get("temp_c") is not None and r["temp_c"] >= 20:
        tip("neutral", f"Het was {r['temp_c']} °C: warmte verhoogt je hartslag met 5–10 slagen. Pas je tempo aan.")

    verdict = ("Goed uitgevoerd" if not any(t["tone"] == "warn" for t in tips)
               else "Kan beter" if len([t for t in tips if t["tone"] == "warn"]) == 1 else "Aandachtspunten")
    if verdict == "Goed uitgevoerd" and any("versnelde je" in t["text"] for t in tips):
        verdict = "Goed, let op het einde"
    return {"type": kind, "type_label": TYPE_LABELS[kind], "verdict": verdict,
            "verdict_cls": "green" if verdict.startswith("Goed") else "orange" if verdict == "Kan beter" else "red",
            "zones_pct": zp, "pacing": pacing, "context": ctx, "good": good, "tips": tips, "efficiency": efficiency, "coach": cc,
            "splits": [{**s, "pace": mmss(s["time"])} for s in splits]}


# --------------------------------------------------------------------------- Garmin Run Coach: doelen per stap
STEP_NL = {"warmup": "Inlopen", "cooldown": "Uitlopen", "interval": "Blok", "recovery": "Herstel", "rest": "Rust", "run": "Lopen"}


def _flat(steps):
    """Stappen achter elkaar, herhalingen uitgeschreven: (stap, rep-nummer of None, groep)."""
    out = []
    for gi, s in enumerate(steps or []):
        if s["kind"] == "repeat":
            for k in range(s["n"]):
                out += [(c, k + 1, gi) for c in s["steps"]]
        else:
            out.append((s, None, gi))
    return out


def coach_check(r, cw):
    """Vergelijk een run met de Coach-training van die dag: per stap gemiddelde hartslag/tempo en tijd binnen het doel.

    De stappen worden op de tijdlijn van de run gelegd (tijd- of afstandsstappen achter elkaar); dat klopt zolang je
    de training op je horloge volgde. Herhalingen worden per soort stap samengevat."""
    st = store.streams(r["id"])
    tm, hr, dist = st.get("time") or [], st.get("heartrate") or [], st.get("distance") or []
    n = min(len(tm), len(dist)) if dist else len(tm)
    if not cw or not cw.get("steps") or n < 60:
        return None
    steps = cw["steps"]
    if cw.get("derived") and len(steps) == 1:  # duur van die dag onbekend: de hele run telt
        steps = [{k: v for k, v in steps[0].items() if k != "secs"}]
    flat, i0, rows = _flat(steps), 0, []
    for s, rep, gi in flat:
        if i0 >= n - 1:
            rows.append({"s": s, "rep": rep, "g": gi, "missing": True})
            continue
        if s.get("secs"):
            end_t = tm[i0] + s["secs"]
            i1 = next((i for i in range(i0, n) if tm[i] >= end_t), n - 1)
        elif s.get("meters") and dist:
            end_d = (dist[i0] or 0) + s["meters"]
            i1 = next((i for i in range(i0, n) if (dist[i] or 0) >= end_d), n - 1)
        else:  # tot de lap-knop: onbekend, neem de rest
            i1 = n - 1
        hs = [hr[i] for i in range(i0, min(i1, len(hr))) if hr[i]]
        secs = (tm[i1] or 0) - (tm[i0] or 0)
        meters = ((dist[i1] or 0) - (dist[i0] or 0)) if dist else None
        row = {"s": s, "rep": rep, "g": gi, "secs": secs, "hr": statistics.mean(hs) if hs else None,
               "pace": secs / meters * 1000 if meters and meters > 50 else None}
        if s.get("hr") and hs:
            lo, hi = s["hr"]
            row["in"] = sum(1 for h in hs if lo <= h <= hi) / len(hs) * 100
            row["above"] = sum(1 for h in hs if h > hi) / len(hs) * 100
        elif s.get("pace") and row["pace"]:
            slow, fast = s["pace"]
            row["in"] = 100.0 if fast - 3 <= row["pace"] <= slow + 3 else 0.0
            row["above"] = 100.0 if row["pace"] < fast - 3 else 0.0
        rows.append(row)
        i0 = i1
    # Samenvatten: losse stappen apart, herhalingen per (groep, soort stap)
    groups = {}
    for x in rows:
        key = (x["g"], x["s"]["kind"]) if x["rep"] else (x["g"], id(x))
        groups.setdefault(key, []).append(x)
    out = []
    for xs in groups.values():
        s, got = xs[0]["s"], [x for x in xs if not x.get("missing")]
        tgt = (f"{s['hr'][0]}–{s['hr'][1]} bpm" if s.get("hr") else
               f"{mmss(s['pace'][1])}–{mmss(s['pace'][0])}/km" if s.get("pace") else "vrij")
        dur = (f"{round(s['secs'] / 60)} min" if s.get("secs", 0) >= 60 else f"{s['secs']} s") if s.get("secs") else \
              (f"{s['meters'] / 1000:g} km".replace(".", ",") if s.get("meters") else "")
        avg = lambda k: statistics.mean(x[k] for x in got if x.get(k) is not None) if any(x.get(k) is not None for x in got) else None
        a_hr, a_pace, a_in, a_above = avg("hr"), avg("pace"), avg("in"), avg("above")
        out.append({"label": STEP_NL.get(s["kind"], "Lopen") if not (len(rows) == 1 and s["kind"] == "interval") else "Lopen",
                    "reps": len(xs) if xs[0]["rep"] else None, "done": len(got), "dur": dur, "target": tgt,
                    "hr": round(a_hr) if a_hr else None, "pace": mmss(a_pace) if a_pace else None,
                    "in_pct": round(a_in) if a_in is not None else None, "above_pct": round(a_above) if a_above is not None else None,
                    "main": s["kind"] in ("interval", "run"), "kind": s["kind"]})
    planned = sum(x["s"].get("secs") or 0 for x in rows)
    derived = cw.get("derived")  # doel overgenomen van dezelfde Coach-training op een andere dag: duur is niet bekend
    return {"title": cw.get("title"), "desc": cw.get("desc"), "steps": out, "derived": derived,
            "planned_min": round(planned / 60) if planned and not derived else None, "done_min": round(r["minutes"])}


def coach_tips(cc, tip):
    """Tips bij de vergelijking met de Coach-training."""
    main = [s for s in cc["steps"] if s["main"] and s["in_pct"] is not None]
    if cc.get("planned_min") and cc["done_min"] < 0.8 * cc["planned_min"]:
        tip("neutral", f"Korter dan gepland: {cc['done_min']} van {cc['planned_min']} min. De vergelijking per stap is daardoor minder precies.")
    for s in main:
        what = f"{s['label'].lower()}{f' ({s['reps']}×)' if s['reps'] else ''}"
        if s["in_pct"] >= 75:
            tip("good", f"Coach-doel gehaald bij {what}: {s['in_pct']}% van de tijd binnen {s['target']}"
                        f"{f' (gem. {s['hr']} bpm)' if s['hr'] else ''}.")
        elif (s["above_pct"] or 0) >= 30:
            tip("warn", f"Te hard bij {what}: {s['above_pct']}% boven {s['target']}"
                        f"{f' (gem. {s['hr']} bpm)' if s['hr'] else ''}. De Coach rekent op deze intensiteit; harder lopen "
                        f"maakt je vermoeider zonder extra winst.")
        else:
            tip("neutral", f"Bij {what} {s['in_pct']}% binnen het doel ({s['target']}). Iets strakker op het doel sturen.")
