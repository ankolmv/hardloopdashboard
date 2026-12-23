# Prestatiedashboard – hardlopen

Meet je loopprestaties met data uit intervals.icu en Garmin Connect, naast het schema van **Garmin Run Coach**.
Het dashboard plant zelf niets: het laat zien hoe je presteert vanaf een instelbare startdatum (standaard 14 december 2026,
het begin van het Coach-plan) en vergelijkt elke run met de doelen van de Coach-training van die dag.

## Setup
1. `pip install -r requirements.txt`
2. `.env` met `INTERVALS_ATHLETE_ID` en `INTERVALS_API_KEY` (zie `.env.example`).
3. Eenmalig Garmin koppelen: `python garmin_login.py` (tokens komen in `.garmin_tokens/`, ~1 jaar geldig).
4. Dubbelklik `start_dashboard.bat` → http://localhost:8765 en klik *Synchroniseren*.

## Tabs
Bovenin staat **Vanaf**: de startdatum (bewaard in `settings.json`, dus op alle apparaten). Overzicht, Prestaties,
Training en Zones tonen alles vanaf die datum; Herstel (laatste 12 weken) en Activiteiten (alle runs) niet.
Ook je prestatieniveau (VDOT "nu", voorspelde tijden, Daniels-tempo's, modeldrempel) gebruikt alleen runs vanaf
die datum. Online filtert de pagina direct; niveau en voorspellingen volgen na de GitHub-run (1–2 min).

| Tab | Inhoud |
|---|---|
| Overzicht | Kerncijfers met verschil sinds de startdatum (VO2max, VDOT, tempo bij 145 bpm, km/week, CTL, Readiness, HRV), Garmin Run Coach (vandaag, komende dagen, fases), herstel van vandaag, analyse laatste run (met Coach-doelen), inzichten |
| Prestaties | VDOT-trend + projectie, Garmin VO2max, voorspelde tijden (model vs Garmin), tempo bij 145 bpm, beste stukken, lactaatdrempel |
| Training | Omvang, CTL/ATL/TSB, Garmin-trainingsbalans, zones (HR/tempo), Training Effect, RPE vs belasting, scenario-schuif |
| Herstel | Training Readiness, HRV met baseline, slaap(fasen), Body Battery, stress, rusthartslag, HR-herstel |
| Zones | Garmin-hartslagzones, tempozones (Garmin-drempel of model), Daniels-tempo's, drempeltempo door de tijd |
| Kracht & yoga | Kies per dag yoga, kracht of beide (kort/middel/lang); sessiespeler met bewegende poppetjes, timer en herhalingsteller; opbouw in fases; uitleg per oefening (waarom, stappen, wat je voelt, fouten, makkelijker/zwaarder) |
| Activiteiten | Alle runs; klik voor Coach-doel per stap, analyse, verloop, splits per km, beste stukken |

## Bestanden
| Bestand | Rol |
|---|---|
| `intervals_client.py` / `garmin_client.py` | API-koppelingen |
| `store.py` | Lokale cache in `data/` |
| `metrics.py` | VDOT, beste stukken, splits, efficiëntie, week- en dagreeksen |
| `projection.py` | Trend, projectie, doel, scenario |
| `analysis.py` | Analyse per training, met vergelijking per stap tegen de Garmin Run Coach-training van die dag |
| `notify.py` | Meldingen via ntfy (na een run, terugblik, storingen) |
| `insights.py` | Inzichten in gewone taal |
| `app.py` (`build_payload`) + `static/index.html` | Server en dashboard |
| `static/kracht.js` | Tabblad Kracht & yoga: oefeningen met animaties (2D-poppetje in lijsten, 3D-pop via three.js in speler en uitleg), sessies samenstellen, opbouw en speler |
| `settings.json` | `start_date` (vanaf wanneer het dashboard prestaties toont), `mobility.log` (gedane kracht/yoga-sessies) |
| `data/garmin/coach.json` | Garmin Run Coach: plan, fases en geplande trainingen met doelen per stap. Garmin geeft alleen de komende dagen; voorbije dagen bewaart het dashboard zelf |

## Hoe de cijfers tot stand komen
- **VDOT (Daniels & Gilbert)** uit (bijna) maximale stukken en uit rustige runs via hartslagreserve, gekalibreerd op je echte inspanningen.
- **Projectie**: gewogen trend van je week-VDOT (26 weken), max ~1 VDOT/maand, afvlakkend, met onzekerheidsband.
- **Duurcorrectie**: vanaf 10 km geleidelijk extra tijd bij weinig km/week of korte lange duurlopen.
- **Hartslagzones** komen uit Garmin Connect (dus van je ingestelde max hartslag). Pas je max hartslag aan in Garmin; na de volgende sync schuiven zones en analyses mee.
- **Tempo bij 145 bpm**: rustige, gelijkmatige duurlopen omgerekend naar 145 bpm; de trend is de mediaan van de laatste 4 runs die niet direct na een zware training vielen.
- **Coach-vergelijking**: de stappen van de Coach-training (tijd of afstand, met hartslag- of tempodoel) worden op de tijdlijn van de run gelegd; per stap gemiddelde hartslag/tempo en % van de tijd binnen het doel. Voor runs van vóór het bewaren krijgt een rustige training (één hartslagdoel, zoals Basis) het doel van dezelfde Coach-training op een andere dag.
- **Garmin Connect** gaat via de onofficiële `garminconnect`-library; als Garmin iets wijzigt valt alleen dat deel weg.

## Kracht & yoga
Oefeningen zonder gewichten tegen stijfheid van fietsen en hardlopen. Kies per dag **yoga**, **kracht** of **beide** en de duur
(kort ~10, middel ~20, lang ~30 min); het dashboard stelt de sessie samen (opwarmen → oefeningen → ontspannen) en begeleidt je
met een bewegende 3D-pop (gekleurd = de spieren die werken of rekken; sleep om te draaien), aftellen, herhalingen tellen, piepjes en
"wissel van kant". De 3D-pop gebruikt three.js (r128, cdnjs) en wordt pas geladen als je een oefening opent; zonder WebGL of
internet blijft het 2D-poppetje staan. Elke krachtsessie bevat benen, heupen/billen, romp (buikspieren), bovenlijf (opdrukken) en kuiten.
- **Opbouw** per onderdeel (kracht en yoga apart) op basis van het aantal gedane sessies, niet van kalenderweken:
  Kennismaken → Basis (6 punten) → Opbouwen (+8) → Sterker (+10) → Onderhoud (+10). Na elke sessie: *goed* = 1 punt,
  *te makkelijk* = 2, *te zwaar* = 0; twee keer achter elkaar te zwaar = een fase terug. Per fase andere varianten, rondes, herhalingen en tijden.
- Sessies worden bewaard in `settings.json` (`mobility.log`), dus op alle apparaten. Online gaat dat via de GitHub-workflow
  (een paar minuten); tot die tijd staat de sessie al op het apparaat zelf.
- Testen zonder te wachten: open het dashboard met `?kyfast` (timers en animaties 10× sneller).

## Meldingen op je telefoon (ntfy)
Installeer de gratis app **ntfy** en draai `powershell -ExecutionPolicy Bypass -File .\set_ntfy.ps1`: dat maakt een geheim kanaal,
zet het lokaal en in GitHub (secret `NTFY_TOPIC`) en stuurt een testbericht. Abonneer je in de app op het getoonde kanaal.
- **Na elke run** een korte analyse: Coach-doel per hoofdstap (% binnen het doel), oordeel en de belangrijkste tip.
- **Zondag 20:00** een terugblik op de week: km en runs, rustig-aandeel, tempo bij 145 bpm en herstel (HRV, rustpols, slaap), telkens t.o.v. vorige week.
- **Storingen**: Garmin-koppeling faalt, GitHub-token verloopt (14/7/3/1 dagen vooraf), of een run in GitHub mislukt.

`notify.py` regelt dit; `data/notify.json` voorkomt dubbele berichten. Test: `python notify.py test` of `python notify.py dry`.

## Garmin-login: pc en cloud apart
De cloud ververst zijn Garmin-token bij elke run; daardoor wordt een gedeelde kopie ongeldig. Gebruik daarom op de
pc een eigen login (`python garmin_login.py`) en deel het tokenbestand niet met de cloud (die heeft zijn eigen token
in de versleutelde cache).

## Online via GitHub (alle apparaten)
De workflow `.github/workflows/dashboard.yml` draait overdag elke 10 minuten, 's nachts elk uur (en bij acties vanaf de site); de site wordt alleen opnieuw gepubliceerd als er iets veranderd is (of na een uur):
cache terugzetten → actie → sync (intervals.icu + Garmin) → statische site bouwen → cache opslaan → GitHub Pages.

- Data op de site is versleuteld (AES-256-GCM, sleutel uit je wachtwoord). Eén payload met een jaar historie; de browser filtert vanaf de startdatum. De cache staat versleuteld in de branch `state`.
- Secrets (Settings → Secrets → Actions): `INTERVALS_ATHLETE_ID`, `INTERVALS_API_KEY`, `GARMIN_TOKENS`
  (inhoud van `.garmin_tokens/garmin_tokens.json`), `DASHBOARD_PASSWORD`, `STATE_KEY` (willekeurige lange tekst).
- Knoppen op de site (sync, Kracht & yoga opslaan) starten de workflow met een fine-grained GitHub-token
  (alleen deze repository, permissie *Actions: Read and write*) dat je per apparaat invult via het tandwiel.
