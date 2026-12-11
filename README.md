# RainWise AI — Online-ready project

Flask decision-support prototype comparing rooftop storage, groundwater recharge and combined rainwater-harvesting systems.

## Features
- Live current weather and 7-day precipitation forecast using Open-Meteo Forecast API.
- Historical rainfall averages from Open-Meteo Archive API using the selected latitude/longitude.
- Editable monthly rainfall inputs with explicit source-status labels.
- Side-by-side best feasible rooftop storage, recharge-only and combined options.
- CSP-style backtracking across harvesting method, tank capacity and filter combinations.
- Preliminary recharge screening using soil category, infiltration rate and groundwater depth.
- Budget/space constraints, indicative cost, savings and payback; all costs are estimates.
- Input validation, SQLite assessment history, report printing and FAQ guidance.
- Five repeatable test scenarios in `tests/test_scenarios.py`.

## Run locally (Windows PowerShell)
```powershell
py -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python app.py
```
If PowerShell blocks activation, use Command Prompt:
```cmd
.venv\Scripts\activate.bat
```
Open http://127.0.0.1:5000.

## Deploy on Render
1. Create a GitHub repository and upload the contents of this folder (not the outer ZIP folder).
2. Sign in to Render and choose **New → Blueprint**; connect that GitHub repository.
3. Render reads `render.yaml`; review the service and persistent disk cost before confirming.
4. After deployment, open the generated `https://<service-name>.onrender.com` URL.
5. Test `/api/health`, fetch live weather, fetch historical rainfall and run the five sample cases.

The supplied Blueprint uses a small persistent disk for SQLite history. Render persistent disks are paid and have service limitations; review current pricing before deploying. If you prefer a free ephemeral service, remove the `disk` block and change `DB_PATH` to `/tmp/rainwise.db`, but assessment history can be lost on restart/redeploy.

## Data sources
- Current weather / 7-day forecast: Open-Meteo Forecast API (`https://api.open-meteo.com/v1/forecast`).
- Historical daily precipitation: Open-Meteo Historical Weather API (`https://archive-api.open-meteo.com/v1/archive`), aggregated into average monthly totals across the previous five years.
- Basemap: OpenStreetMap tiles via Leaflet.

The app is online-dependent for weather, historical data, map tiles and CDN assets. The rainfall history is model/reanalysis data, not a direct local rain-gauge measurement. Cite Open-Meteo and OpenStreetMap in academic documentation and review their terms/attribution for your deployment.

## Model limitations
- This is a student decision-support prototype, not certified engineering design.
- Soil/infiltration/groundwater are user-entered screening data; no live CGWB aquifer integration.
- Recharge structures require local hydrogeological, water-quality, setback and regulatory checks.
- Cost, maintenance, savings and payback are illustrative; replace with current quotations/tariffs.
- Monthly yield is a potential runoff estimate, not a full daily tank simulation.
- A recharge pit is not a storage tank; tank litres displayed for recharge options are not pit capacity.
