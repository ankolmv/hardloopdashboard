"""Meldingen via ntfy (https://ntfy.sh): analyse na een run, wekelijkse terugblik en storingen.

Na elke sync aangeroepen (`python cloud.py notify`). Een logboek in data/notify.json voorkomt dubbele berichten.
Zonder NTFY_TOPIC (omgeving of .env) wordt er niets verstuurd.

Lokaal testen:  python notify.py test          (stuurt een testbericht)
                python notify.py dry           (laat zien wat er nu verstuurd zou worden, zonder te versturen)
"""
import datetime as dt
import json
import os
import sys
import urllib.request

import paths

LOG_PATH = os.path.join(paths.DATA, "notify.json")
REVIEWS_PATH = os.path.join(paths.DATA, "reviews.json")
UA = {"User-Agent": "hardloopdashboard/1.0"}


# --------------------------------------------------------------------------- basis
def _topic():
    t = os.environ.get("NTFY_TOPIC")
    if t:
        return t.strip()
    try:
        from intervals_client import load_env
        return (load_env().get("NTFY_TOPIC") or "").strip() or None
    except Exception:
        return None


def dashboard_url():
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if "/" in repo:
        owner, name = repo.split("/", 1)
        return f"https://{owner}.github.io/{name}/"
    return "http://localhost:8765/"


def send(title, message, tags=(), priority=3, click=None, dry=False):
    """Eén bericht naar ntfy (JSON, zodat UTF-8 in titel en tekst goed gaat)."""
    topic = _topic()
    if dry or not topic:
        print(f"[{'dry' if dry else 'geen NTFY_TOPIC'}] {title}\n{message}\n")
        return False
    body = json.dumps({"topic": topic, "title": title, "message": message, "tags": list(tags),
                       "priority": priority, "click": click or dashboard_url()}).encode()
    req = urllib.request.Request("https://ntfy.sh/", data=body, headers={**UA, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        r.read()
    print(f"Melding verstuurd: {title}")
    return True


def _load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _save(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1, ensure_ascii=False)


def load_reviews():
    return _load(REVIEWS_PATH, [])


def _fmt(x, nd=1):
    return f"{x:.{nd}f}".replace(".", ",") if x is not None else "–"


def _mmss(s):
    return f"{int(s) // 60}:{int(round(s)) % 60:02d}" if s else "–"


def _avg(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


# --------------------------------------------------------------------------- berichten
def run_msg(p):
    L = p["overview"].get("last_session")
    if not L:
        return None
    tips = [t for t in L.get("tips", []) if t.get("tone") == "warn"] + L.get("good", []) + L.get("tips", [])
    lines = [f"{L['type_label']} · {_fmt(L['km'])} km · {L['pace']}/km" + (f" · gem. {L['avg_hr']} bpm" if L.get("avg_hr") else "")]
    cc = L.get("coach")
    if cc:  # Garmin Run Coach: per hoofdstap het doel en hoe vaak je erbinnen zat
        main = [s for s in cc["steps"] if s.get("main") and s.get("in_pct") is not None]
        parts = [f"{f'{s['reps']}× ' if s.get('reps') else ''}{s['target']}: {s['in_pct']}% binnen" for s in main]
        lines.append(f"Coach ({cc['title']}): " + ("; ".join(parts) if parts else "geen doel per stap"))
    lines.append(f"Oordeel: {L['verdict']}")
    if tips:
        lines.append(tips[0]["text"])
    return f"✓ {L['name']}", "\n".join(lines)


def weekly_review(p, today):
    """Terugblik op de week (ma–zo): omvang, rustig-aandeel, tempo bij vaste hartslag en herstel, t.o.v. vorige week."""
    ws = today - dt.timedelta(days=today.weekday())
    prev_ws = ws - dt.timedelta(days=7)
    weeks = {w["week"]: w for w in (p.get("training") or {}).get("weeks") or []}
    w, pw = weeks.get(ws.isoformat()), weeks.get(prev_ws.isoformat()) or {}
    if not w:
        return None
    acts = [a for a in p.get("activities") or [] if ws.isoformat() <= a["date"] <= today.isoformat()]
    lines = [f"{_fmt(w['km'])} km in {w['runs']} runs" + (f", langste {_fmt(w['longest'])} km" if w.get("longest") else "")
             + (f" (vorige week {_fmt(pw.get('km'))} km)" if pw.get("km") else "")]
    if w.get("z_low") is not None:
        easy = (p.get("zones") or {}).get("easy_label", "rustig")
        lines.append(f"Rustig ({easy}): {w['z_low']}% van je looptijd" + (" ✓" if w["z_low"] >= 75 else " · doel ~80%"))
    hp = (p.get("performance") or {}).get("hr_pace") or {}
    pts = [x for x in hp.get("points") or [] if not x.get("tired")]
    this = _avg([x["at_ref"] for x in pts if x["date"] >= ws.isoformat()])
    before = _avg([x["at_ref"] for x in pts if prev_ws.isoformat() <= x["date"] < ws.isoformat()])
    if this:
        d = (before - this) if before else None
        lines.append(f"Tempo bij {hp.get('ref', 145)} bpm: {_mmss(this)}/km"
                     + (f" ({abs(round(d))} s/km {'sneller' if d > 0 else 'langzamer'} dan vorige week)" if d is not None and abs(d) >= 1 else
                        " (gelijk aan vorige week)" if d is not None else ""))
    rec = (p.get("recovery") or {}).get("days") or []
    cur = [r for r in rec if r["date"] >= ws.isoformat()]
    old = [r for r in rec if prev_ws.isoformat() <= r["date"] < ws.isoformat()]
    h = []
    for key, label, unit, nd in (("hrv", "HRV", " ms", 0), ("rhr", "rustpols", "", 0), ("sleep_h", "slaap", " u", 1)):
        a, b = _avg([r.get(key) for r in cur]), _avg([r.get(key) for r in old])
        if a is not None:
            h.append(f"{label} {_fmt(a, nd)}{unit}" + (f" ({'+' if a - b >= 0 else ''}{_fmt(a - b, nd)})" if b is not None else ""))
    if h:
        lines.append("Herstel: " + ", ".join(h))
    return {"week": ws.isoformat(), "label": w.get("label"), "range": w.get("range"), "created": today.isoformat(),
            "title": f"Terugblik {w.get('label') or ''}".strip(), "lines": lines, "km": w["km"], "runs": len(acts)}


def token_expiry():
    """Vervaldatum van de GitHub-token voor de knoppen (fine-grained tokens geven die mee in een header)."""
    tok, repo = os.environ.get("ACTIONS_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not (tok and repo):
        return None
    req = urllib.request.Request(f"https://api.github.com/repos/{repo}",
                                 headers={**UA, "Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            exp = r.headers.get("github-authentication-token-expiration")
    except urllib.error.HTTPError as e:
        return "invalid" if e.code in (401, 403) else None
    except Exception:
        return None
    return dt.date.fromisoformat(exp[:10]) if exp else None


# --------------------------------------------------------------------------- hoofdingang
def run(p, now=None, dry=False):
    now = now or dt.datetime.now()
    today = now.date()
    log = _load(LOG_PATH, {})
    sent = []

    def out(title, msg, **kw):
        send(title, msg, dry=dry, **kw)
        sent.append(title)

    # ---- nieuwe run geanalyseerd
    L = p["overview"].get("last_session")
    if L:
        if "last_run" not in log:
            log["last_run"] = L["id"]  # eerste keer: alleen onthouden
        elif L["id"] != log["last_run"]:
            if L["date"] >= (today - dt.timedelta(days=1)).isoformat():
                m = run_msg(p)
                if m:
                    out(*m, tags=["runner"])
            log["last_run"] = L["id"]

    # ---- wekelijkse terugblik: zondag vanaf 20:00
    ws = (today - dt.timedelta(days=today.weekday())).isoformat()
    if today.weekday() == 6 and now.hour >= 20 and log.get("week") != ws:
        rv = weekly_review(p, today)
        if rv:
            reviews = [r for r in load_reviews() if r["week"] != rv["week"]] + [rv]
            if not dry:
                _save(REVIEWS_PATH, reviews[-26:])
            out(rv["title"], "\n".join(rv["lines"]), tags=["bar_chart"])
        log["week"] = ws

    # ---- storingen (max. 1 melding per soort per dag)
    fails = log.setdefault("fail", {})

    def fail(kind, title, msg):
        if fails.get(kind) != today.isoformat():
            out(title, msg, tags=["warning"], priority=4)
            fails[kind] = today.isoformat()

    g = (p.get("meta") or {}).get("garmin")
    log["garmin_bad"] = (log.get("garmin_bad", 0) + 1) if (p.get("garmin_linked") and g and g != "ok") else 0
    if log["garmin_bad"] >= 2:
        fail("garmin", "Garmin-koppeling werkt niet",
             f"Garmin gaf een fout ({g}). Readiness, slaap en de Coach-trainingen worden niet bijgewerkt. "
             "Oplossing: draai op je pc 'python garmin_login.py' en daarna set_secrets.ps1.")
    if log.get("token_checked") != today.isoformat():
        exp = token_expiry()
        log["token_checked"] = today.isoformat()
        if exp == "invalid":
            fail("token", "GitHub-token werkt niet meer",
                 "De knoppen op de site (synchroniseren, opslaan) werken niet. Maak een nieuwe token en draai set_actions_token.ps1.")
        elif isinstance(exp, dt.date):
            left = (exp - today).days
            if left in (14, 7, 3, 1, 0) or left < 0:
                fail("token", f"GitHub-token verloopt {'vandaag' if left == 0 else 'is verlopen' if left < 0 else f'over {left} dagen'}",
                     f"Vervaldatum {exp.isoformat()}. Maak op github.com een nieuwe fine-grained token (Actions: read and write "
                     "op deze repository) en draai set_actions_token.ps1, anders werken de knoppen op de site niet meer.")

    if not dry:
        _save(LOG_PATH, log)
    return sent


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "test":
        ok = send("Test van je hardloopdashboard", "Als je dit ziet, werken de meldingen. 🏃", tags=["white_check_mark"])
        print("Verstuurd." if ok else "Niet verstuurd: zet eerst NTFY_TOPIC (set_ntfy.ps1).")
    elif cmd == "dry":
        import app
        when = dt.datetime.fromisoformat(sys.argv[2]) if len(sys.argv) > 2 else None
        p = app.build_payload()
        print(run(p, when, dry=True) or "Nu niets te versturen.")
    else:
        sys.exit(__doc__)
