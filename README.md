# Spotter — Weather-Aware Truck Routing API (Django)

Django JSON API that plans **three truck routes**, samples the weather along
each route at the truck's estimated arrival time, scores every checkpoint with
the assessment's risk/load rules, and recommends the safest option.

* Routing: **OSRM** public demo server (OpenStreetMap data) — no API key
* Weather: **Open-Meteo** hourly forecast (`wind_speed_10m`, `rain`,
  `showers`, `snowfall`, `wind_gusts_10m`, …) — no API key, CC BY 4.0
* Geocoding: **Open-Meteo Geocoding** (GeoNames) — no API key
* Deployment target: Vercel (`app.wsgi.application`, detected automatically)

The companion Next.js frontend lives in `spotter-frontend-hamed` and talks to
this API from the browser.

---

## 1. Quick start

```bash
uv sync
DJANGO_DEBUG=1 uv run python manage.py runserver 127.0.0.1:8000
```

Smoke test:

```bash
curl http://127.0.0.1:8000/api/health
curl 'http://127.0.0.1:8000/api/geocode?q=Chicago&limit=3'
curl -X POST http://127.0.0.1:8000/api/routes \
  -H 'Content-Type: application/json' \
  -d '{
    "origin": {"lat": 41.85003, "lon": -87.65005, "label": "Chicago, IL"},
    "destination": {"lat": 29.7604, "lon": -95.3698, "label": "Houston, TX"},
    "departure": "2026-12-09T15:00:00Z",
    "load_lbs": 36000,
    "sample_interval_miles": 25
  }'
```

Run the tests (no database, no network required — the upstreams are mocked):

```bash
uv run python manage.py check
uv run python manage.py test -v 2
```

---

## 2. How a plan is produced

```
POST /api/routes
      │
      ▼
payloads.py      validate + clamp (departure inside the 16 day forecast horizon)
      │
      ▼
routing.py       OSRM alternatives → shaped via-point fall-backs → 3 candidates
      │           (per-segment distance/duration from OSRM annotations)
      ▼
planner.py       sample every 10/25/50 mi, ETA = departure + segment time
      │
      ▼
weather.py       group checkpoints by ETA hour, batch coordinates, cache
      │
      ▼
risk.py          wind/rain/snow bands + truck load rules → checkpoint risk
      │
      ▼
risk.summarize + ranking_key → miles by risk, average risk, recommendation
```

### 2.1 Always three route options

The OSRM demo server returns only one or two options even with
`alternatives=true` (verified for NYC→Chicago, Seattle→Portland, …). To honour
the "3 route options" requirement the planner:

1. requests `alternatives=true` and keeps every distinct option;
2. if fewer than three came back, routes through a **via point pushed sideways**
   off the primary corridor (perpendicular to the route bearing at the
   midpoint, `clamp(12% of length, 5–90 mi)`, both sides, escalating offsets);
3. rejects candidates within 1 % of an existing length or more than 1.75× the
   primary distance, so the three options stay genuinely different;
4. sorts the result by drive time.

### 2.2 Checkpoints and ETAs

* Sampling distance is `10`, `25` or `50` miles (request field
  `sample_interval_miles`, default `25`), starting at mile 0 and always
  including the destination.
* OSRM returns `annotations=distance,duration` per segment (verified to align
  1:1 with the full geometry, including multi-leg shaped routes), so the ETA at
  any mile marker is interpolated from real travel times rather than a constant
  speed. Consecutive legs are concatenated.
* ETAs are UTC ISO-8601 strings; the frontend renders them in local time.
* Checkpoints per route are capped (default 400) — the sampling interval is
  widened automatically for very long trips.

### 2.3 Weather sampling cost

Checkpoints are de-duplicated to `(lat rounded to 3 dp, lon rounded to 3 dp,
ETA hour)` tuples, then grouped **by hour** so each Open-Meteo call covers the
narrowest possible window (one hour × the handful of coordinates needed for
it). Requests run in parallel (6 workers) and every point is cached for 15
minutes. A 1,086 mile trip sampled every 25 miles across three routes costs

---

## 3. Risk rules

Each checkpoint is classified from measured **hourly rates** (Open-Meteo hourly
buckets: `wind_speed_10m` in mph, `rain + showers` in in/hr, `snowfall` in
in/hr; requested with `precipitation_unit=inch&wind_speed_unit=mph`). Bands are
inclusive on the lower bound.

| Condition | Low | Moderate | High | Severe | No travel |
|---|---|---|---|---|---|
| Wind (mph) | `< 25` | `25 – 34.99` | `35 – 44.99` | `45 – 54.99` | `≥ 55` |
| Rain (in/hr) | `< 0.10` | `0.10 – 0.249` | `0.25 – 0.499` | `0.50 – 1.00` | `> 1.00` |
| Snow (in/hr) | `< 0.5` | `0.5 – 0.999` | `1.0 – 1.999` | `2.0 – 3.0` | `> 3.0` |

A checkpoint's risk is the **worst** of its wind, rain and snow bands, after the
load rules below are applied to wind.

### 3.1 Truck load rules

| Measured wind | Load | Effective wind risk |
|---|---|---|
| `≥ 55 mph` | any | **no travel** |
| `45 – 54.99 mph` | `> 30,000 lb` | **no travel** (≤ 30,000 lb stays severe) |
| `35 – 44.99 mph` | `> 40,000 lb` | **severe** (escalated from high) |
| otherwise | any | weather table value |

Every escalation is attached to the checkpoint as a human readable `hazards`
entry, e.g. `"Wind 48 mph with 44,000 lb load (>30,000 lb): no travel"`, so the
UI can explain exactly why a segment was flagged.

### 3.2 Route aggregation

Each checkpoint owns the segment from its mile marker to the next one:

* `miles_by_risk` — miles per level (`none`, `low`, `moderate`, `high`,
  `severe`, `no_travel`)
* `severe_miles`, `high_miles`, `no_travel_miles`
* `average_risk_score` — mileage-weighted mean of `none=0 … no_travel=5`
* `worst_risk`, `max_wind_mph`, `max_rain_in_hr`, `max_snow_in_hr`

---

## 4. Recommendation

Routes are ranked lexicographically by `risk.ranking_key`:

1. **fewest severe miles** — `no_travel` miles count as "severe or worse"
   because travel is prohibited there;
2. ties prefer **fewer no-travel miles**;
3. **fewest high miles**;
4. **lowest mileage-weighted average risk**;
5. **shortest travel time** (distance is the final tie-break).

The response includes `recommendation.reasoning` (a sentence explaining the
decision against the runner-up), `recommendation.criteria` (the ordered rules)
and `recommendation.score` so the UI can show its working.

Example:

```json
"recommendation": {
  "route_id": "route-2",
  "ranked_route_ids": ["route-2", "route-1", "route-3"],
  "reasoning": "Route 2 ranks first with 0 mi at severe or worse (0 mi no-travel), 12 mi high risk, an average risk score of 1.06 and 20h 15m of driving. It cuts 40 mi of severe/no-travel exposure compared with Route 1.",
  "criteria": [
    "Fewest severe miles (no-travel miles count as severe or worse)",
    "Fewest high risk miles",
    "Lowest mileage weighted average risk",
    "Shortest travel time"
  ],
  "score": {"severe_or_worse_miles": 0.0, "high_miles": 12.0, "average_risk_score": 1.06, "duration_hours": 20.25}
}
```


---

## 5. API reference

All responses are JSON. Errors use
`{"error": {"code", "message", "field"?, "provider"?}}`.

### `GET /api/health`

```json
{"status": "ok", "service": "spotter-weather-routing", "version": 1}
```

### `GET /api/geocode?q=<term>&limit=5`

Proxies the Open-Meteo geocoding API (`limit` 1–10).

```json
{"query": "Chicago", "results": [
  {"name": "Chicago", "label": "Chicago, Illinois, United States",
   "lat": 41.85003, "lon": -87.65005, "country_code": "US",
   "admin1": "Illinois", "timezone": "America/Chicago"}
]}
```

### `POST /api/routes`

Request:

```json
{
  "origin": {"lat": 41.85003, "lon": -87.65005, "label": "Chicago, IL"},
  "destination": {"lat": 29.7604, "lon": -95.3698, "label": "Houston, TX"},
  "departure": "2026-12-09T15:00:00Z",
  "load_lbs": 36000,
  "sample_interval_miles": 25
}
```

Response (abridged):

```json
{
  "request": {"origin": {...}, "destination": {...},
              "departure": "2026-12-09T15:00:00Z",
              "load_lbs": 36000.0, "sample_interval_miles": 25},
  "routes": [{
    "id": "route-1", "label": "Route 1", "strategy": "osrm",
    "distance_miles": 1085.7, "duration_hours": 19.76,
    "eta": "2026-12-10T10:45:00Z",
    "geometry": [[41.85, -87.65], "..."],
    "checkpoints": [{
      "mile": 0.0, "lat": 41.85, "lon": -87.65,
      "eta": "2026-12-09T15:00:00Z", "hours_from_start": 0.0,
      "wind_mph": 11.0, "gust_mph": 20.5, "rain_in_hr": 0.0, "snow_in_hr": 0.0,
      "temp_f": 44.0, "weather_code": 3, "weather_available": true,
      "risk": "low", "risk_score": 1,
      "wind_risk": "low", "load_rule": null,
      "conditions": {"wind": "low", "rain": "low", "snow": "low"},
      "hazards": []
    }],
    "summary": {"miles_by_risk": {"...": 0.0}, "severe_miles": 0.0,
                "high_miles": 0.0, "no_travel_miles": 0.0,
                "worst_risk": "moderate", "average_risk_score": 1.02,
                "max_wind_mph": 31.2, "max_rain_in_hr": 0.04,
                "max_snow_in_hr": 0.0,
                "load_rule_hits": {"wind_45_54_heavy_load": 0},
                "escalated_checkpoints": 0,
                "checkpoint_count": 45,
                "distance_miles": 1085.7, "duration_hours": 19.76},
    "tags": ["Fastest", "Shortest"], "via": null, "recommended": true
  }],
  "recommended_route_id": "route-1",
  "recommendation": {"...": "..."},
  "load_rules": {
    "load_lbs": 36000.0,
    "heavy_load_lbs": 30000,
    "very_heavy_load_lbs": 40000,
    "rules": [
      {"id": "wind_55_any_load", "description": "Wind ≥ 55 mph → no travel for any load",
       "result": "no_travel", "load_condition_met": true},
      {"id": "wind_45_54_heavy_load",
       "description": "Wind 45–54 mph with load > 30,000 lb → no travel",
       "result": "no_travel", "load_condition_met": true},
      {"id": "wind_35_44_very_heavy_load",
       "description": "Wind 35–44 mph with load > 40,000 lb → severe",
       "result": "severe", "load_condition_met": false}
    ]
  },
  "warnings": [],
  "attribution": {"...": "..."},
  "generated_at": "2026-12-08T15:20:11Z"
}
```

Field notes:

* `checkpoints[].wind_risk` — the wind band **after** the load rules were applied
  (this is what feeds `conditions.wind` and the overall `risk`).
* `checkpoints[].load_rule` — id of the load rule that escalated the checkpoint
  (`wind_55_any_load`, `wind_45_54_heavy_load`, `wind_35_44_very_heavy_load`) or
  `null`.
* `summary.load_rule_hits` / `summary.escalated_checkpoints` — how often the load
  rules changed the outcome on that route.
* `load_rules` — the three rules with `load_condition_met`, so a UI can show
  whether the requested load is even eligible for each escalation.
* `rain_in_hr` comes from Open-Meteo `rain + showers` and `snow_in_hr` from
  `snowfall`; both are **hourly rates in inches/hour** (requested with
  `precipitation_unit=inch`). `0.00` therefore means the forecast has no
  precipitation at that hour, not a parsing problem.

Validation notes:

* `departure` must be ISO-8601; naive values are treated as UTC. Departures in
  the past are moved to the current hour, and departures beyond the 16-day
  forecast horizon are clamped — both add a human readable `warnings` entry.
* `load_lbs` must be `0 … 120,000`.
* `sample_interval_miles` must be `10`, `25` or `50`.
* Unknown/missing weather at a checkpoint is treated as **low** risk and
  reported in `warnings`.

### `POST /api/heatmap`

Builds the corridor forecast matrix behind the 0–48 h slider. The frontend
echoes the geometry it already has, so the endpoint is stateless.

```json
{
  "route_id": "route-1",
  "geometry": [[41.85, -87.65], [41.86, -87.7]],
  "departure": "2026-12-09T15:00:00Z",
  "load_lbs": 36000,
  "hours": 48,
  "corridor_step_miles": 50,
  "lateral_offsets_miles": [-12, 0, 12]
}
```

Response:

```json
{
  "start": "2026-12-09T15:00:00Z",
  "hours": 49,
  "step_miles": 50.0,
  "lateral_offsets_miles": [-12.0, 0.0, 12.0],
  "cells": [{
    "mile": 0.0, "lat": 41.85, "lon": -87.65, "offset_miles": 0.0,
    "risk": [1, 1, 2, 3],
    "wind_mph": [11, 12, 18, 25],
    "rain_in_hr": [0.0, 0.01, 0.0, 0.0],
    "snow_in_hr": [0.0, 0.0, 0.0, 0.0],
    "weather_available": true
  }],
  "legend": [{"level": "low", "label": "Low", "score": 1}],
  "warnings": [],
  "attribution": "Weather: Open-Meteo (CC BY 4.0) · Corridor sampled along the selected route",
  "generated_at": "2026-12-08T15:21:04Z"
}
```

`risk` holds one score per hour (`0 = none … 5 = no travel`), starting at
`start`. Cells are sampled along the route every `corridor_step_miles` and
offset sideways by each `lateral_offsets_miles` value, capped at
`HEATMAP_MAX_CELLS` (240) so the Open-Meteo request and the JSON payload stay
small (~65 KB for a 1,000 mile corridor, a few KB gzipped).


---

### Verifying the weather values and the load rules

The API returns exactly what Open-Meteo reports, so a calm/dry forecast produces
`0.00 in/hr` rainfall and snowfall at every checkpoint and no wind band above
"low" — that is a genuine result, not a parsing failure. To confirm the pipeline
end to end:

```bash
# Rain: a route that intersects a rainy forecast shows non-zero rain + High risk
curl -s -X POST http://127.0.0.1:8000/api/routes -H 'Content-Type: application/json' -d '{
  "origin": {"lat": 35.14953, "lon": -90.04898, "label": "Memphis, TN"},
  "destination": {"lat": 29.95465, "lon": -90.07507, "label": "New Orleans, LA"},
  "departure": "2026-12-13T18:00:00Z", "load_lbs": 30000, "sample_interval_miles": 25
}' | python3 -c 'import json,sys; d=json.load(sys.stdin); s=d["routes"][0]["summary"]; print(s["max_rain_in_hr"], s["high_miles"], s["worst_risk"])'

# Load rule: high wind + heavy load escalates to "no travel"
curl -s -X POST http://127.0.0.1:8000/api/routes -H 'Content-Type: application/json' -d '{
  "origin": {"lat": 41.13998, "lon": -104.82025, "label": "Cheyenne, WY"},
  "destination": {"lat": 40.76078, "lon": -111.89105, "label": "Salt Lake City, UT"},
  "departure": "2026-12-09T10:00:00Z", "load_lbs": 36000, "sample_interval_miles": 25
}' | python3 -c 'import json,sys; d=json.load(sys.stdin); r=d["routes"][0]; cps=[c for c in r["checkpoints"] if c["load_rule"]]; print(r["summary"]["no_travel_miles"], cps[0]["load_rule"], cps[0]["hazards"])'
```

Both numbers depend on the live forecast, so pick a departure that meets the
wind/rain you want to exercise. Useful checks:

* `checkpoints[].load_rule` is non-null only when a load rule actually changed
  the wind band.
* `summary.escalated_checkpoints > 0` on a route means the load mattered for
  that plan.
* Loading 55,000 lb makes the `wind_55_any_load` rule visible as soon as a
  checkpoint reaches 55 mph; 45,000 lb arms the `>40,000 lb` severe rule.
* `rain_in_hr`/`snow_in_hr` are rates, not accumulations; a forecast with
  drizzle legitimately shows values like `0.01`.


## 6. Configuration

All settings have working defaults; only the ones you want to override need to
be set (locally in the shell, on Vercel in *Project → Settings → Environment
Variables*).

| Variable | Default | Purpose |
|---|---|---|
| `DJANGO_DEBUG` | off | Local development (`1` enables `localhost`, `127.0.0.1`) |
| `DJANGO_SECRET_KEY` | dev key | Set a private key in production |
| `DJANGO_ALLOWED_HOSTS` | Vercel hostnames | Extra hosts, comma separated |
| `FRONTEND_ALLOWED_ORIGINS` | `http://localhost:3001,http://127.0.0.1:3001,https://spotter-frontend-hamed.vercel.app` | CORS allow list |
| `ALLOW_VERCEL_APP_ORIGINS` | `true` | Also allow `https://*.vercel.app` preview origins |
| `OSRM_BASE_URL` | `https://router.project-osrm.org` | Point at a self-hosted OSRM |
| `OSRM_PROFILE` | `driving` | OSRM profile segment |
| `OPEN_METEO_FORECAST_URL` | `https://api.open-meteo.com/v1/forecast` | Forecast endpoint |
| `OPEN_METEO_GEOCODING_URL` | `https://geocoding-api.open-meteo.com/v1/search` | Geocoding endpoint |
| `SPOTTER_HTTP_TIMEOUT` | `8` | Generic upstream timeout (seconds) |
| `SPOTTER_ROUTING_TIMEOUT` | `12` | OSRM timeout |
| `SPOTTER_WEATHER_TIMEOUT` | `10` | Open-Meteo timeout |
| `SPOTTER_HTTP_RETRIES` | `3` | Attempts per upstream request |
| `ROUTING_CACHE_SECONDS` | `600` | Reserved for route caching |
| `WEATHER_CACHE_SECONDS` | `900` | Weather point/window cache |
| `HEATMAP_CACHE_SECONDS` | `600` | Corridor matrix cache |
| `MAX_CHECKPOINTS_PER_ROUTE` | `400` | Sampling cap |
| `MAX_LOAD_LBS` | `120000` | Validation limit |
| `HEATMAP_MAX_CELLS` | `240` | Corridor cell cap |

Provider usage: OSRM's demo server is best-effort (no SLA, light use only),
Open-Meteo's free tier allows ~600 calls/minute and 10,000/day and requires
attribution (returned in every payload as `attribution`).

---

## 7. Project structure

```
app/
├── settings.py          # env driven settings, cache, provider URLs, CORS list
├── middleware.py        # ~40 line CORS middleware (allow list + Vercel previews)
├── urls.py              # /, /api/health, /api/geocode, /api/routes, /api/heatmap
├── views.py             # thin JSON views: parse → service → JSON / error mapping
├── services/
│   ├── http.py          # shared requests session, timeouts, retries, UpstreamError
│   ├── geocoding.py     # Open-Meteo geocoding client
│   ├── routing.py       # OSRM candidates, via-point shaping, sampling, RDP simplify
│   ├── weather.py       # hourly batching, per-point caching, nearest-hour sampling
│   ├── risk.py          # threshold tables, load rules, aggregation, ranking key
│   ├── payloads.py      # request validation + clamping (PlanRequest/HeatmapRequest)
│   ├── planner.py       # orchestration + tags + recommendation + warnings
│   └── heatmap.py       # corridor cells + hourly risk matrix (+ cache)
└── tests/
    ├── test_risk.py     # every threshold boundary, load rules, ranking
    ├── test_routing.py  # sampling, ETA interpolation, RDP, annotation fallback
    ├── test_weather.py  # parsing, derived in/hr rates, batching, caching
    ├── test_planner.py  # mocked upstreams → 3 routes, recommendation, warnings
    ├── test_heatmap.py  # offsets × hours matrix, caching, missing data
    └── test_api.py      # status codes, validation, CORS preflight
```

There is **no database**: the app is stateless apart from the in-process cache,
which keeps Vercel cold starts fast.

---

## 8. Deploying to Vercel

Vercel detects `manage.py` and serves `app.wsgi.application`, so no
`vercel.json` is required. Functions use Fluid compute (300 s default), and the
plan endpoint finishes in ~2–6 s because upstream calls are parallelised.

```bash
vercel --prod
```

Set at least `DJANGO_SECRET_KEY`, and add your frontend origin to
`FRONTEND_ALLOWED_ORIGINS` if it is not the default
`https://spotter-frontend-hamed.vercel.app`. Requests from any
`https://*.vercel.app` origin are allowed by default so preview deployments
work.

---

## 9. Known limitations

* **OSRM demo server**: light-use only, no SLA. It also exposes the car profile,
  so durations are free-flow passenger-car estimates — no truck speed caps,
  hours-of-service or rest breaks are modelled. Point `OSRM_BASE_URL` at a
  truck-configured OSRM/Valhalla instance to change that.
* **Hourly granularity**: risk uses the hourly forecast bucket nearest to each
  checkpoint ETA (no sub-hour interpolation).
* **Forecast horizon**: Open-Meteo's free forecast covers 16 days; departures
  beyond that are clamped with a warning.
* **Heatmap scope**: the corridor is built around the *selected* route (±12 mi,
  50-mile spacing, 0–48 h from departure) to keep upstream cost and payload
  bounded; switch routes to see another corridor.
* **No persistence**: plans are not stored; the frontend keeps the current plan
  in memory and refetches on demand.

---

## 10. Evaluation walkthrough

| Requirement | Where to look |
|---|---|
| 3 route options from a routing API | `services/routing.py::plan_candidates` (alternatives + via-point fallback, de-duplicated) |
| Sample weather every 10/25/50 mi at arrival time | `routing.sample_positions`, `planner.plan`, `weather.weather_at_points` |
| Risk + load rules | `services/risk.py` (tables, `wind_risk_for_load`, pinned by `tests/test_risk.py`) |
| Best route by severe/high miles, average risk, time | `risk.ranking_key`, `planner._recommend`, `planner._reasoning` |
| Routes/checkpoints/ETAs/summaries/heatmap data | `POST /api/routes`, `POST /api/heatmap` |
| Code quality | typed dataclasses, single-purpose services, 58 unit tests, no DB |
| Robustness | validation + clamping, retries, partial weather degradation, gzip, caching, CORS |

roughly 20 upstream calls instead of one call per checkpoint.
