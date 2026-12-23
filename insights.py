"""Automatische inzichten in gewone taal, per categorie."""
import statistics

import metrics as M


def _pace(s):
    if not s:
        return "–"
    m, s = divmod(int(round(s)), 60)
    return f"{m}:{s:02d}/km"


def _time(s):
    s = int(round(s))
    h, r = divmod(s, 3600)
    m, s = divmod(r, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _recent(daily, key, n):
    return [d[key] for d in daily[-n:] if d.get(key) is not None]


def build(weeks, runs, tr, hr_points, hr_ref, n_weeks, daily, snap, model_preds, zone_labels=("Z1–Z2", "Z3", None)):
    """Lijst van {cat, tone, title, text}. tone: good | warn | neutral | info.

    weeks, runs en hr_points beginnen bij de startdatum van het dashboard."""
    out = []
    add = lambda cat, tone, title, text: out.append({"cat": cat, "tone": tone, "title": title, "text": text})
    active = [w for w in weeks if w["runs"]]

    # ---- Prestatie
    if tr and tr["n"] >= 3:
        pm = tr["raw_slope"] * 4.35
        if abs(pm) < 0.2:
            add("prestatie", "neutral", "Stabiel niveau", f"Je VDOT schommelt rond {tr['now']:.1f}.")
        elif pm > 0:
            sec5k = M.race_time(tr["now"], 5000) - M.race_time(tr["now"] + pm, 5000)
            capped = " De projectie rekent voorzichtiger (max ~1 per maand)." if tr["raw_slope"] > tr["slope"] else ""
            add("prestatie", "good", "Je wordt sneller",
                f"Je VDOT stijgt ~{pm:.1f} per maand, ongeveer {sec5k:.0f} s winst op 5 km per maand.{capped}")
        else:
            add("prestatie", "warn", "Dalende lijn", f"Je VDOT daalt ~{abs(pm):.1f} per maand. Kijk naar herstel, slaap en omvang.")

    vo2 = next((d["vo2max"] for d in reversed(daily) if d.get("vo2max")), None)
    if vo2 and tr:
        gap = vo2 - tr["now"]
        if gap > 4:
            add("prestatie", "info", "Je motor is groter dan je resultaten",
                f"Garmin schat je VO2max op {vo2:.0f}, je wedstrijdniveau (VDOT) is {tr['now']:.1f}. Dat verschil "
                f"van {gap:.0f} punten zit in loopeconomie en uithoudingsvermogen: veel rustige kilometers, "
                f"langere duurlopen en drempeltraining zetten je motor beter om in snelheid.")

    gp = (snap or {}).get("race") or {}
    if gp.get("10k") and model_preds.get("10k"):
        diff = model_preds["10k"] - gp["10k"]
        add("prestatie", "neutral", "Garmin vs. model",
            f"Garmin voorspelt {_time(gp['10k'])} op 10 km, het model {_time(model_preds['10k'])}. "
            + ("Garmin is optimistischer: het baseert zich vooral op VO2max." if diff > 30 else
               "Ze liggen dicht bij elkaar." if abs(diff) <= 30 else "Het model is optimistischer dan Garmin."))

    fresh = [p for p in hr_points if not p.get("tired")]
    if len(fresh) >= 4:
        first = statistics.median(p["at_ref"] for p in fresh[:2])
        last = statistics.median(p["at_ref"] for p in fresh[-2:])
        d = first - last
        if abs(d) >= 3:
            add("prestatie", "good" if d > 0 else "warn", "Aerobe fitheid",
                f"Bij hartslag {hr_ref} loop je nu ~{_pace(last)}: {abs(d):.0f} s/km "
                f"{'sneller' if d > 0 else 'langzamer'} dan aan het begin (startdatum).")
        else:
            add("prestatie", "neutral", "Aerobe fitheid", f"Bij hartslag {hr_ref} loop je stabiel ~{_pace(last)}.")
    elif hr_points:
        add("prestatie", "info", "Tempo bij vaste hartslag",
            f"Nog {len(fresh)} rustige run(s) sinds de startdatum; vanaf 4 runs is de trend bij {hr_ref} bpm te zien.")

    # ---- Training
    if len(weeks) >= 4:
        a = sum(w["km"] for w in weeks[-2:])
        b = sum(w["km"] for w in weeks[-4:-2])
        if b > 10 and a > b * 1.3:
            add("training", "warn", "Snelle opbouw",
                f"Je omvang steeg {round((a / b - 1) * 100)}% in 2 weken ({b:.0f} → {a:.0f} km). "
                f"Sprongen van >30% gaan samen met meer blessures.")
    zl = [w for w in active[-4:] if w.get("z_low") is not None]
    if zl:
        low = statistics.mean(w["z_low"] for w in zl)
        mid = statistics.mean(w["z_mid"] for w in zl)
        if low < 70:
            easy, midl, cap = zone_labels
            add("training", "warn", "Te vaak 'gemiddeld hard'",
                f"{low:.0f}% van je looptijd was rustig ({easy}) en {mid:.0f}% in {midl}. Sterke duurlopers "
                f"doen ~80% rustig." + (f" Houd rustige runs onder {cap} bpm." if cap else " Rustiger rustige runs = meer progressie."))
        else:
            add("training", "good", "Goede intensiteitsverdeling", f"{low:.0f}% van je looptijd was rustig.")
    acwr = next((d["acwr"] for d in reversed(daily) if d.get("acwr")), None)
    if acwr:
        if acwr > 1.5:
            add("training", "warn", "Belasting piekt", f"Je acute/chronische belasting is {acwr:.1f} (Garmin). Boven 1,5 stijgt het blessurerisico.")
        elif acwr < 0.8:
            add("training", "neutral", "Rustige periode", f"Je acute/chronische belasting is {acwr:.1f}: je traint minder dan je gewend bent.")
    tea = [r["te_aerobic"] for r in runs[-10:] if r.get("te_aerobic")]
    if len(tea) >= 4:
        high = sum(1 for x in tea if x >= 4)
        if high >= len(tea) * 0.5:
            add("training", "warn", "Veel zware prikkels",
                f"{high} van je laatste {len(tea)} runs had een aerobe Training Effect ≥ 4. Wissel af met echt rustige runs (TE 2-3).")
    dec = [r["decoupling"] for r in runs[-8:] if r.get("decoupling") is not None]
    if dec and statistics.median(dec) > 5:
        add("training", "neutral", "Duurvermogen", f"Op langere runs loopt je hartslag ~{statistics.median(dec):.0f}% op t.o.v. je tempo. "
                                                  f"Onder 5% = sterke aerobe basis. Langere rustige duurlopen helpen.")

    # ---- Herstel
    hrv7, hrv28 = _recent(daily, "hrv", 7), _recent(daily, "hrv", 28)
    if len(hrv7) >= 4 and len(hrv28) >= 14:
        r = statistics.mean(hrv7) / statistics.mean(hrv28) - 1
        if r < -0.07:
            add("herstel", "warn", "HRV lager dan normaal", f"Je HRV is deze week {abs(r) * 100:.0f}% onder je maandgemiddelde. Plan wat rust in.")
        elif r > 0.05:
            add("herstel", "good", "Goed hersteld", f"Je HRV ligt {r * 100:.0f}% boven je maandgemiddelde.")
    sl = _recent(daily, "sleep_h", 7)
    if len(sl) >= 4:
        avg = statistics.mean(sl)
        add("herstel", "warn" if avg < 7 else "good", "Slaap",
            f"Gemiddeld {avg:.1f} uur per nacht deze week." + (" Onder 7 uur herstel je trager." if avg < 7 else ""))
    rd = _recent(daily, "readiness", 7)
    if rd:
        add("herstel", "good" if rd[-1] >= 60 else "warn" if rd[-1] < 40 else "neutral", "Training Readiness",
            f"Vandaag {rd[-1]:.0f}/100 (gemiddeld {statistics.mean(rd):.0f} deze week).")
    bb = _recent(daily, "bb_high", 7)
    if len(bb) >= 3 and statistics.mean(bb) < 60:
        add("herstel", "warn", "Body Battery laag", f"Je Body Battery komt gemiddeld maar tot {statistics.mean(bb):.0f}. Je laadt 's nachts onvoldoende op.")

    if n_weeks < 6:
        add("prestatie", "info", "Nog weinig data", f"Pas {n_weeks} weken met volledige data; trends worden elke week betrouwbaarder.")
    return out
