# F1 2026 Season Sheets

A Formula 1 season dashboard drawn as a timekeeper's lap chart, and the self-updating data pipeline behind it.

**Live: [rowanflynnpilot.github.io/f1-dashboard](https://rowanflynnpilot.github.io/f1-dashboard/)**

![The Overview sheet: the last Grand Prix as a lap chart beside the drivers' standings](docs/overview.png)

Three public sources are fetched, joined, validated and deployed on a schedule with no server and no manual step, apart from one: YouTube blocks cloud IPs, so reaction-video transcripts are fetched from a home machine. Every figure on the page traces back to a source and a fetch time printed on the sheet.

## What it shows

| Sheet | What's on it |
|---|---|
| **Overview** | The last Grand Prix as a lap chart (positions by lap, pit stops, yellow flags) with a stopwatch scrubber, the standings, the podium and the next race |
| **Standings** | The title fight (points left, who can still win, what clinches it, simulated odds and a what-if grid) or the season in review, how the odds moved and how well they did, the championships, points progression, where each driver finishes, each team's qualifying gap to pole, a generated season narrative |
| **Race Results** | Every race and sprint classification with starting grid, places gained, lap-1 gains, on-track passes and OpenF1 sector data |
| **Sector Times** | Best sectors and speed traps per session, a circuit map coloured by the fastest team in each sector |
| **Telemetry** | Race replay on the circuit outline, gap to the winner, lap times with the weather, race-pace distributions, positions, tyre strategy and fuel-corrected degradation, undercuts, mini-sector dominance, and Lap Compare: two drivers' speed, throttle and brake through the same lap |
| **Head to Head** | Driver ratings (season percentiles in nine metrics, with a downloadable card and a link per driver), a model of how much is the driver and how much the car, and team-mate battles in qualifying, race finishes and points |
| **Pit Stops** | Every stop of every race, ranked against that race's median, with the pit-lane time and the time stationary in the box |
| **Quotes** | What drivers said after each session, extracted from F1's reaction videos |
| **Schedule** | The calendar in your time zone, with sprint weekends and results |

Every view has its own URL, so links go straight to it, for example [the Spanish GP replay at lap 30](https://rowanflynnpilot.github.io/f1-dashboard/#tab=telemetry&r=14&lap=30). Back and Forward move between sheets, and a finished season stays open at `?season=2026`.

![Telemetry: the race replay at lap 30 with the gap-to-winner chart](docs/telemetry.png)

## The analytics

Every derived number has a "How this is computed" note under its chart, and the logic lives in one tested module, [`src/data.js`](src/data.js), shared by the app and the build scripts.

- **Green-flag laps.** Race pace, consistency and tyre degradation use only representative laps: no lap 1, no in- or out-laps, nothing under a safety car or VSC (or the restart lap), nothing over 107% of the driver's median.
- **Fuel-corrected degradation.** A car gets about 0.03 s a lap quicker as it burns fuel, which hides tyre wear, so the stint slope adds it back.
- **Filtered overtakes.** OpenF1 records every position swap; about four in five are pit cycles, lapping or safety-car shuffles. What's left counts as a pass.
- **Title odds.** A seeded Monte Carlo replays the remaining sessions thousands of times, drawing each driver's results from their own season, beside the exact maths of points left and clinch conditions.
- **Checked against what happened.** The odds are rerun as they stood after every round. One title can't test them, so the same simulation is scored on 396 smaller calls (who scores at the next race): its squared error is about 40% lower than giving everyone the same chance. The backtest also caught a fault: one win in round 1 used to read as a 100% title chance.
- **Driver or car.** A rank-ordered logit model splits each finishing order between the two, after [van Kesteren and Bergkamp](https://arxiv.org/abs/2203.08489), with settings cross-validated race by race and ranges from resampling.
- **Percentiles.** Driver ratings rank nine season metrics among drivers with five or more starts and ship precomputed in `season-stats.json`, so the browser doesn't download every race to work them out.

[docs/DATA.md](docs/DATA.md) describes every file and field, and the licences the data comes under.

During the season, the Title Fight sheet does the maths:

![The Title Fight: points left, the clinch condition, simulated title odds and a what-if grid](docs/title-fight.png)

Afterwards, the odds are held to account:

![How the Odds Moved: title odds after each round, beside a table of what the simulation said and what happened](docs/odds.png)

![Driver or Car: each driver's and each car's chance of finishing ahead of an average rival, with ranges](docs/driver-or-car.png)

Every driver has a shareable ratings card, drawn in the browser from the same numbers, with a link back to their page:

![A Driver Ratings card: Max Verstappen's season percentiles in nine metrics](docs/ratings-card.png)

## How it works

```mermaid
flowchart LR
  J["Jolpica F1 API<br/>results, standings, calendar"] --> FJ["fetch-f1-data.mjs"]
  O["OpenF1 API<br/>laps, positions, stints, car telemetry"] --> FO["fetch-openf1-data.mjs<br/>incremental cache"]
  Y["F1 on YouTube<br/>reaction videos"] -. "transcripts, fetched locally" .-> FQ["fetch-driver-quotes.py<br/>Claude, JSON schema"]
  FJ --> V{"validate-data.mjs"}
  FO --> V
  FQ --> V
  FJ --> S["build-season-stats.mjs<br/>percentiles, models"]
  FO --> S
  S --> V
  V -- pass --> B["vite build"] --> P["GitHub Pages"]
  P --> C["commit data back to main<br/>cache, baseline, keepalive"]
  P --> A["React app<br/>static JSON, lazy-loaded meetings"]
  O -. "Lap Compare, on demand" .-> A
```

A GitHub Actions workflow runs on every push and on eight staggered slots each race weekend, because GitHub starts scheduled runs hours late.

- **Three sources, one join.** Jolpica supplies the official classification, OpenF1 the lap-by-lap data. Their names disagree (OpenF1's "Bahrain Grand Prix" is Jolpica's "Bahrain Grand Prix in Malaysia"), so meetings are joined to rounds by race date and stamped with the round.
- **Incremental, and it persists itself.** A race weekend is final once its race has lap positions, so OpenF1 meetings are served from a cache that CI commits back to `main` after each deploy. The same commit keeps the validator's baseline current and keeps the repository active, so GitHub never disables the schedule for inactivity.
- **Validated before it ships.** `validate-data.mjs` fails the deploy on malformed data (a truncated classification, a season under way with no standings) or on data that shrank since the last deploy, so a bad fetch leaves the previous site live. A new season legitimately starts empty and is recognised as such, and a manual `allow_shrink` covers a round leaving the calendar.
- **Fails soft, and says so.** Each source can fail without blocking the others. The run then turns red, and a job summary lists what each source shipped and whether quotes lag the results. A second failure in a row opens a GitHub issue, which closes itself on recovery: in November 2026 the results source began refusing unidentified clients, and red runs alone went unnoticed for a month.
- **Easy on its sources.** Every request says who is asking. Rounds that settled two weeks ago come from the previous file, so a run makes about a dozen requests to Jolpica instead of a hundred, with a full refetch each week to pick up corrections.
- **Correct under real-world edge cases.** Teams follow each round's classification (2026: Lawson moved to Red Bull at round 12, so head-to-heads and team breakdowns split at that round). Retirements come from Jolpica's position text, not its numeric position. The points delta follows the round the standings cover, which matters on a sprint Saturday.
- **Pre-rendered, then hydrated.** The build renders the Overview to HTML with the day's data, so the first sheet paints with the page instead of after the script; React then adopts that HTML rather than redrawing it. Both renders use the build's clock and UTC so they match exactly. Lighthouse mobile: performance 100 (89–94 with the throttling applied for real rather than simulated), accessibility 100, layout shift ~0.
- **Precomputed where a browser would struggle.** Lap Compare's default view ships inside the meeting file, so the Telemetry tab opens without live API calls; OpenF1's free tier allows about three requests a second.
- **LLM extraction with guardrails.** Quotes are extracted from auto-captions with a JSON schema, a per-round roster so a mid-season seat change doesn't relabel older quotes, explicit handling of truncated or refused responses, and manual overrides for misattributions.

## Design

The visual system is written down in [DESIGN.md](DESIGN.md): ruled timing sheets on a dark bench, every figure in Courier Prime, each car in its team colour, no glows or gradients. [PRODUCT.md](PRODUCT.md) records who the dashboard is for and what it has to do.

## Run it locally

```bash
npm ci
npm run fetch-all   # Jolpica + OpenF1 into public/
npm run dev
```

Driver quotes need Python 3.10+, `pip install youtube-transcript-api anthropic requests` and an `ANTHROPIC_API_KEY`:

```bash
python scripts/fetch-driver-quotes.py --fetch-transcripts   # from a home connection
python scripts/fetch-driver-quotes.py                       # extract quotes
```

## Quality gates

- `npm run lint` runs ESLint with React's hooks rules as errors.
- `npm test` runs node:test over the fetch helpers, the validator and the dashboard's data transforms.
- `npm run e2e` runs a Playwright smoke test of the built site at phone and desktop sizes: every sheet opens without errors, and the pre-rendered Overview hydrates without a mismatch or layout shift.
- CI runs lint and tests before any data is fetched, the validator before the build, and the smoke test before the deploy.

## Project layout

```
.github/workflows/deploy.yml   fetch → validate → build → deploy → commit data back
scripts/                       fetch scripts, validator, commit and summary helpers
src/App.jsx                    the dashboard: every sheet and component
src/prerender.jsx              server entry for the build-time pre-render of the Overview
src/data.js                    pure data logic (transforms, joins, race pace, passes, title odds, percentiles, models)
src/styles.css                 design tokens and sheet styles
public/                        fetched data (data.json, openf1/, driver-quotes.json, season-stats.json, tracks.json)
docs/DATA.md                   data dictionary: every file and field
test/                          node:test suites
e2e/                           Playwright smoke test of the built site
```

## Credits

Race data from [Jolpica F1](https://github.com/jolpica/jolpica-f1) and [OpenF1](https://openf1.org). Driver quotes are extracted from [Formula 1's YouTube channel](https://www.youtube.com/@Formula1). Circuit outlines come from [bacinger/f1-circuits](https://github.com/bacinger/f1-circuits).

The code is MIT-licensed. The race data is not: Jolpica and OpenF1 publish it under [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/) (credit, non-commercial, share alike), and it remains theirs. Formula 1 names, driver photos and team logos belong to their owners. This is an unofficial fan project and is not affiliated with Formula 1.
