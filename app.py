
from flask import Flask, render_template, request, jsonify
import sqlite3
import json
import os
import time
import urllib.request
import urllib.parse
import urllib.error
from datetime import date, timedelta, datetime

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 8 * 1024 * 1024

DB_PATH = os.environ.get(
    'DB_PATH',
    os.path.join(os.path.dirname(__file__), 'rainwise.db')
)

AVAILABLE_LOCATIONS = ['Bengaluru', 'Chennai', 'Mumbai', 'Delhi', 'Hyderabad', 'Kochi', 'Other']

RUNOFF = {
    'Concrete': 0.85,
    'Tiles': 0.80,
    'Metal': 0.90,
    'Other': 0.70
}

MONTHS = [
    'Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
    'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'
]

METHODS = [
    {
        'name': 'Rooftop storage',
        'kind': 'storage',
        'base': 6500,
        'space': 1.5,
        'desc': 'Collect roof runoff through first-flush and filtration into a covered tank.'
    },
    {
        'name': 'Recharge pit',
        'kind': 'recharge',
        'base': 11000,
        'space': 4.0,
        'desc': 'Direct filtered surplus to a site-assessed infiltration pit.'
    },
    {
        'name': 'Recharge trench',
        'kind': 'recharge',
        'base': 15000,
        'space': 6.0,
        'desc': 'Distribute runoff along a shallow infiltration trench.'
    },
    {
        'name': 'Recharge shaft / well',
        'kind': 'recharge',
        'base': 22000,
        'space': 3.0,
        'desc': 'A specialist recharge structure requiring hydrogeological approval.'
    },
    {
        'name': 'Combined storage + recharge',
        'kind': 'combined',
        'base': 17000,
        'space': 6.0,
        'desc': 'Store usable water and route excess to a suitable recharge structure.'
    }
]

FILTERS = [
    {'name': 'Basic screen + first flush', 'cost': 1800, 'space': 0.4},
    {'name': 'Sediment + sand filter', 'cost': 4200, 'space': 0.8},
    {'name': 'Multi-stage filter', 'cost': 7500, 'space': 1.2}
]

TANKS = [500, 1000, 2000, 3000, 5000, 7500, 10000]


# --------------------------------------------------
# DATABASE
# --------------------------------------------------

def db():
    c = sqlite3.connect(DB_PATH)
    c.row_factory = sqlite3.Row
    return c


def init_db():
    with db() as c:
        c.execute('''
            CREATE TABLE IF NOT EXISTS assessments(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                location TEXT,
                annual_rain REAL,
                harvest REAL,
                demand REAL,
                coverage REAL,
                recommendation TEXT,
                score REAL,
                latitude REAL,
                longitude REAL
            )
        ''')


# --------------------------------------------------
# HISTORICAL RAINFALL
# --------------------------------------------------

RAINFALL_CACHE = {}
RAINFALL_CACHE_SECONDS = 21600  # 6 hours

def monthly_rainfall(lat, lon):
    cache_key = (round(float(lat), 3), round(float(lon), 3))
    cached = RAINFALL_CACHE.get(cache_key)
    if cached and time.time() - cached['time'] < RAINFALL_CACHE_SECONDS:
        return cached['monthly'], cached['source']

    end = date.today() - timedelta(days=6)
    start = end - timedelta(days=365 * 5)

    # Primary historical source: Open-Meteo archive.
    open_meteo_error = None
    try:
        q = urllib.parse.urlencode({
            'latitude': lat,
            'longitude': lon,
            'start_date': start.isoformat(),
            'end_date': end.isoformat(),
            'daily': 'precipitation_sum',
            'timezone': 'auto'
        })
        req = urllib.request.Request(
            'https://archive-api.open-meteo.com/v1/archive?' + q,
            headers={'User-Agent': 'RainWiseAI/3.0'}
        )
        with urllib.request.urlopen(req, timeout=12) as response:
            data = json.loads(response.read().decode())

        dates = data.get('daily', {}).get('time', [])
        vals = data.get('daily', {}).get('precipitation_sum', [])
        buckets = {}
        for ds, value in zip(dates, vals):
            if value is None:
                continue
            y, m = map(int, ds[:7].split('-'))
            buckets.setdefault((y, m), 0.0)
            buckets[(y, m)] += float(value)

        sums = [0.0] * 12
        years = [0] * 12
        for (year, month), value in buckets.items():
            sums[month - 1] += value
            years[month - 1] += 1

        if all(years):
            monthly = [round(sums[i] / years[i], 1) for i in range(12)]
            year_count = len(set(year for year, month in buckets))
            source = (
                f'Open-Meteo historical archive (reanalysis): average monthly totals '
                f'across {year_count} available years; modelled grid data, not a local rain-gauge reading'
            )
            RAINFALL_CACHE[cache_key] = {
                'time': time.time(), 'monthly': monthly, 'source': source
            }
            return monthly, source
        open_meteo_error = 'Open-Meteo returned incomplete monthly coverage.'
    except Exception as e:
        open_meteo_error = str(e)
        app.logger.warning('Open-Meteo historical rainfall failed: %s', open_meteo_error)

    # Backup historical source: NASA POWER daily corrected precipitation.
    # PRECTOTCORR is a gridded precipitation estimate in mm/day.
    nasa_start = start.strftime('%Y%m%d')
    nasa_end = end.strftime('%Y%m%d')
    nasa_q = urllib.parse.urlencode({
        'parameters': 'PRECTOTCORR',
        'community': 'RE',
        'longitude': lon,
        'latitude': lat,
        'start': nasa_start,
        'end': nasa_end,
        'format': 'JSON'
    })
    nasa_url = (
        'https://power.larc.nasa.gov/api/temporal/daily/point?' + nasa_q
    )
    nasa_req = urllib.request.Request(
        nasa_url,
        headers={'User-Agent': 'RainWiseAI/3.0'}
    )
    with urllib.request.urlopen(nasa_req, timeout=25) as response:
        nasa_data = json.loads(response.read().decode())

    parameter_data = (
        nasa_data.get('properties', {})
        .get('parameter', {})
        .get('PRECTOTCORR', {})
    )
    nasa_buckets = {}
    for stamp, value in parameter_data.items():
        if value is None or float(value) < 0:
            continue
        year, month = int(stamp[:4]), int(stamp[4:6])
        nasa_buckets.setdefault((year, month), 0.0)
        nasa_buckets[(year, month)] += float(value)

    nasa_sums = [0.0] * 12
    nasa_years = [0] * 12
    for (year, month), value in nasa_buckets.items():
        nasa_sums[month - 1] += value
        nasa_years[month - 1] += 1

    if not all(nasa_years):
        raise RuntimeError(
            'Both historical sources returned incomplete data. '
            f'Open-Meteo: {open_meteo_error}'
        )

    monthly = [round(nasa_sums[i] / nasa_years[i], 1) for i in range(12)]
    year_count = len(set(year for year, month in nasa_buckets))
    source = (
        f'NASA POWER PRECTOTCORR daily data: average monthly totals '
        f'across {year_count} available years; gridded satellite/reanalysis estimate, '
        'not a local rain-gauge reading'
    )
    RAINFALL_CACHE[cache_key] = {
        'time': time.time(), 'monthly': monthly, 'source': source
    }
    app.logger.info('Historical rainfall served by NASA POWER backup for %s', cache_key)
    return monthly, source


# --------------------------------------------------
# CSP RECOMMENDATION ENGINE
# --------------------------------------------------

def csp_options(
    budget, space, harvest, monthly, soil,
    gw_depth, infiltration, demand_daily, tariff, water_fraction
):

    feasible = []
    evaluated = 0

    rejected = {
        'budget': 0,
        'space': 0,
        'soil / recharge': 0,
        'storage / demand': 0,
        'other': 0
    }

    annual_demand = demand_daily * 365

    target = max(
        500,
        min(10000, demand_daily * 30, max(500, harvest * 0.20))
    )

    soil_fit = {
        'sandy': 1.0,
        'loam': 0.78,
        'unknown': 0.45,
        'clay': 0.10,
        'rock': 0.18
    }.get(soil, 0.45)

    infiltration_fit = min(
        1.0, max(0.0, infiltration) / 100.0
    )

    groundwater_fit = (
        1.0 if 3 <= gw_depth <= 30
        else (0.45 if gw_depth > 30 else 0.0)
    )

    recharge_site_fit = (
        0.45 * soil_fit
        + 0.35 * infiltration_fit
        + 0.20 * groundwater_fit
    )

    recharge_ok = (
        soil not in ('unknown', 'clay', 'rock')
        and infiltration >= 5
        and gw_depth >= 3
    )

    demand_coverage = min(
        1.0, harvest / max(annual_demand, 1)
    )

    surplus_ratio = max(
        0.0, harvest - annual_demand
    ) / max(harvest, 1)

    for method in METHODS:
        for tank in TANKS:
            for filt in FILTERS:
                evaluated += 1
                cost = method['base'] + filt['cost'] + tank * 2.8

                footprint = (
                    method['space'] + filt['space'] + tank / 3500
                )

                if method['kind'] == 'recharge':
                    footprint += 0.5

                reasons = []

                if cost > budget:
                    reasons.append('budget')

                if footprint > space:
                    reasons.append('space')

                if (
                    method['kind'] in ('recharge', 'combined')
                    and not recharge_ok
                ):
                    reasons.append('soil / recharge')

                if (
                    tank > max(1000, demand_daily * 60)
                    or tank > max(2000, harvest * 0.75)
                ):
                    reasons.append('storage / demand')

                if reasons:
                    for reason in set(reasons):
                        rejected[reason] += 1
                    continue

                storage_fit = min(1.0, tank / max(target, 1))

                affordability = max(
                    0, 1 - cost / max(budget, 1)
                )

                space_fit = max(
                    0, 1 - footprint / max(space, 0.1)
                )

                if method['kind'] == 'storage':
                    strategy_fit = (
                        0.42 * demand_coverage
                        + 0.33 * storage_fit
                        + 0.25 * space_fit
                    )

                elif method['kind'] == 'recharge':
                    strategy_fit = (
                        0.62 * recharge_site_fit
                        + 0.23 * max(surplus_ratio, 0.25)
                        + 0.15 * space_fit
                    )

                else:
                    strategy_fit = (
                        0.42 * demand_coverage
                        + 0.28 * storage_fit
                        + 0.20 * recharge_site_fit
                        + 0.10 * space_fit
                    )

                score = 100 * (
                    0.72 * strategy_fit
                    + 0.18 * affordability
                    + 0.10 * space_fit
                )

                usable = min(harvest, annual_demand, tank * 12)

                annual_savings = (
                    usable * tariff * water_fraction
                    if method['kind'] in ('storage', 'combined')
                    else 0
                )

                annual_maintenance = cost * 0.03

                payback = (
                    cost / max(annual_savings - annual_maintenance, 1)
                    if annual_savings > annual_maintenance
                    else None
                )

                feasible.append({
                    'method': method['name'],
                    'kind': method['kind'],
                    'description': method['desc'],
                    'tank_l': tank,
                    'filter': filt['name'],
                    'estimated_cost': round(cost),
                    'space_m2': round(footprint, 2),
                    'score': round(score, 1),
                    'strategy_score': round(strategy_fit * 100, 1),
                    'affordability_score': round(affordability * 100, 1),
                    'space_score': round(space_fit * 100, 1),
                    'estimated_annual_savings_inr': round(annual_savings),
                    'estimated_annual_maintenance_inr': round(annual_maintenance),
                    'payback_years': (
                        round(payback, 1)
                        if payback and payback < 100
                        else None
                    ),
                    'recharge_site_score': round(recharge_site_fit * 100, 1),
                    'caveat': (
                        'Indicative planning estimate; '
                        'verify local rates and engineering design.'
                    )
                })

    feasible.sort(key=lambda x: x['score'], reverse=True)

    rejected_total = sum(rejected.values())
    # Each candidate is counted once as feasible or rejected. A candidate
    # failing multiple constraints contributes to each relevant reason count.
    trace = {
        'evaluated': evaluated,
        'feasible': len(feasible),
        'rejected_total': sum(
            1 for method in METHODS for tank in TANKS for filt in FILTERS
        ) - len(feasible),
        'reasons': rejected
    }
    return feasible, rejected, target, trace


# --------------------------------------------------
# HOME PAGE
# --------------------------------------------------

@app.route('/')
def index():
    return render_template(
        'index.html',
        locations=AVAILABLE_LOCATIONS,
        months=MONTHS
    )


# --------------------------------------------------
# HISTORICAL RAINFALL API
# --------------------------------------------------

@app.route('/api/rainfall', methods=['POST'])
def rainfall():
    try:
        d = request.get_json(force=True) or {}
        lat = float(d['latitude'])
        lon = float(d['longitude'])
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            return jsonify({'error': 'Invalid coordinates.'}), 400
        vals, source = monthly_rainfall(lat, lon)
        return jsonify({
            'monthly_mm': vals,
            'annual_mm': round(sum(vals), 1),
            'source': source,
            'verified_source': True
        })
    except (KeyError, TypeError, ValueError) as e:
        return jsonify({'error': 'Please provide valid latitude and longitude.'}), 400
    except Exception as e:
        app.logger.warning('Historical rainfall unavailable: %s', str(e))
        return jsonify({
            'error': 'Historical rainfall is temporarily unavailable. Please try again later.',
            'verified_source': False
        }), 503


# --------------------------------------------------
# FAST WEATHER API
# --------------------------------------------------

# Cache successful provider responses to reduce load on both services.
WEATHER_CACHE = {}
WEATHER_CACHE_SECONDS = 1800
WEATHER_RETRY_AFTER = {}
WEATHER_ERROR_COOLDOWN = 600


def fetch_met_norway_weather(lat, lon):
    """Fetch and normalize a global forecast from MET Norway."""
    params = urllib.parse.urlencode({'lat': lat, 'lon': lon})
    url = 'https://api.met.no/weatherapi/locationforecast/2.0/compact?' + params
    req = urllib.request.Request(
        url,
        headers={
            'User-Agent': 'RainWiseAI/3.0 (https://github.com/preethamm2007-bit/RainWise-AI)',
            'Accept': 'application/json'
        }
    )
    with urllib.request.urlopen(req, timeout=10) as response:
        payload = json.loads(response.read().decode())

    series = payload.get('properties', {}).get('timeseries', [])
    if not series:
        raise ValueError('MET Norway returned an empty forecast.')

    current_entry = series[0]
    current_data = current_entry.get('data', {})
    current_details = current_data.get('instant', {}).get('details', {})
    current_period = (
        current_data.get('next_1_hours')
        or current_data.get('next_6_hours')
        or current_data.get('next_12_hours')
        or {}
    )
    current_period_details = current_period.get('details', {})

    current = {
        'temperature_2m': current_details.get('air_temperature'),
        'relative_humidity_2m': current_details.get('relative_humidity'),
        'wind_speed_10m': (
            round(float(current_details['wind_speed']) * 3.6, 1)
            if current_details.get('wind_speed') is not None else None
        ),
        'precipitation': current_period_details.get('precipitation_amount')
    }

    # MET Norway provides precipitation for forecast intervals, not instants.
    # Select one interval per timestamp for rainfall totals, but inspect every
    # available interval for probability and descriptive weather symbols.
    daily_groups = {}
    for item in series:
        stamp = item.get('time', '')
        if len(stamp) < 10:
            continue
        day = stamp[:10]
        data = item.get('data', {})
        instant = data.get('instant', {}).get('details', {})
        group = daily_groups.setdefault(day, {
            'precipitation': 0.0,
            'has_precipitation': False,
            'probabilities': [],
            'temperatures': [],
            'symbols': []
        })

        chosen_period = (
            data.get('next_1_hours')
            or data.get('next_6_hours')
            or data.get('next_12_hours')
            or {}
        )
        chosen_details = chosen_period.get('details', {})
        amount = chosen_details.get('precipitation_amount')
        if amount is not None:
            group['precipitation'] += float(amount)
            group['has_precipitation'] = True

        for period_name in ('next_1_hours', 'next_6_hours', 'next_12_hours'):
            period = data.get(period_name) or {}
            details = period.get('details', {})
            probability = details.get('probability_of_precipitation')
            if probability is not None:
                group['probabilities'].append(float(probability))
            symbol = period.get('summary', {}).get('symbol_code')
            if symbol and symbol not in group['symbols']:
                group['symbols'].append(symbol)

        temperature = instant.get('air_temperature')
        if temperature is not None:
            group['temperatures'].append(float(temperature))

        for temp_key in ('air_temperature_max', 'air_temperature_min'):
            value = chosen_details.get(temp_key)
            if value is not None:
                group['temperatures'].append(float(value))

    days = sorted(daily_groups)[:7]
    if len(days) < 7:
        raise ValueError('MET Norway returned fewer than seven forecast days.')

    precipitation = []
    probabilities = []
    highs = []
    lows = []
    symbols = []
    for day in days:
        group = daily_groups[day]
        precipitation.append(
            round(group['precipitation'], 1)
            if group['has_precipitation'] else None
        )
        probabilities.append(
            round(max(group['probabilities']), 1)
            if group['probabilities'] else None
        )
        temps = group['temperatures']
        highs.append(round(max(temps), 1) if temps else None)
        lows.append(round(min(temps), 1) if temps else None)
        symbols.append(group['symbols'][0] if group['symbols'] else None)

    return {
        'source': 'MET Norway Locationforecast API (backup provider)',
        'timezone': 'UTC',
        'current': current,
        'daily': {
            'time': days,
            'precipitation_sum': precipitation,
            'rain_sum': precipitation,
            'precipitation_probability_max': probabilities,
            'temperature_2m_max': highs,
            'temperature_2m_min': lows,
            'weather_code': symbols
        },
        'cached': False,
        'demo': False,
        'provider': 'met.no'
    }


@app.route('/api/weather', methods=['POST'])
def weather():
    key = None
    try:
        d = request.get_json(force=True) or {}
        lat = float(d['latitude'])
        lon = float(d['longitude'])
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            return jsonify({'error': 'Invalid coordinates.'}), 400

        key = (round(lat, 3), round(lon, 3))
        now = time.time()
        cached = WEATHER_CACHE.get(key)
        if cached and now - cached['time'] < WEATHER_CACHE_SECONDS:
            result = dict(cached['data'])
            result['cached'] = True
            return jsonify(result)

        errors = []

        # Primary provider: Open-Meteo.
        if now >= WEATHER_RETRY_AFTER.get(key, 0):
            try:
                params = urllib.parse.urlencode({
                    'latitude': lat,
                    'longitude': lon,
                    'current': 'temperature_2m,relative_humidity_2m,precipitation,rain,showers,weather_code,wind_speed_10m',
                    'daily': 'precipitation_sum,rain_sum,precipitation_probability_max,temperature_2m_max,temperature_2m_min',
                    'forecast_days': 7,
                    'timezone': 'auto'
                })
                req = urllib.request.Request(
                    'https://api.open-meteo.com/v1/forecast?' + params,
                    headers={'User-Agent': 'RainWiseAI/3.0'}
                )
                with urllib.request.urlopen(req, timeout=8) as response:
                    data = json.loads(response.read().decode())

                result = {
                    'source': 'Open-Meteo Forecast API (primary provider)',
                    'timezone': data.get('timezone'),
                    'current': data.get('current', {}),
                    'daily': data.get('daily', {}),
                    'cached': False,
                    'demo': False,
                    'provider': 'open-meteo'
                }
                WEATHER_CACHE[key] = {'time': time.time(), 'data': result}
                WEATHER_RETRY_AFTER.pop(key, None)
                return jsonify(result)
            except urllib.error.HTTPError as e:
                errors.append('Open-Meteo HTTP ' + str(e.code))
                app.logger.warning('Open-Meteo HTTP error: %s %s', e.code, e.reason)
                if e.code == 429:
                    WEATHER_RETRY_AFTER[key] = time.time() + WEATHER_ERROR_COOLDOWN
            except Exception as e:
                errors.append('Open-Meteo: ' + str(e))
                app.logger.warning('Open-Meteo request failed: %s', str(e))
        else:
            errors.append('Open-Meteo cooling down after rate limit')

        # Backup provider: MET Norway Locationforecast (global coverage).
        try:
            result = fetch_met_norway_weather(lat, lon)
            WEATHER_CACHE[key] = {'time': time.time(), 'data': result}
            return jsonify(result)
        except Exception as e:
            errors.append('MET Norway: ' + str(e))
            app.logger.warning('MET Norway backup failed: %s', str(e))

        # If both providers fail, return only the last real successful response.
        if cached:
            result = dict(cached['data'])
            result.update({'cached': True, 'stale': True})
            result['message'] = 'Both live providers are unavailable; showing the last successful forecast.'
            return jsonify(result)

        app.logger.error('All weather providers failed for %s: %s', key, '; '.join(errors))
        return jsonify({
            'error': 'Both live weather providers are temporarily unavailable. Please retry later.',
            'providers': ['Open-Meteo', 'MET Norway']
        }), 503

    except (KeyError, TypeError, ValueError):
        return jsonify({'error': 'Please provide valid latitude and longitude.'}), 400
    except Exception:
        app.logger.exception('Weather endpoint error')
        return jsonify({'error': 'Live weather could not be fetched. Please retry later.'}), 503


# --------------------------------------------------
# RAINWATER HARVESTING ANALYSIS API
# --------------------------------------------------

@app.route('/api/analyze', methods=['POST'])
def analyze():

    d = request.get_json(force=True)

    try:
        location = str(d.get('location', ''))[:100]

        if d.get('rainfall_verified') is not True:
            return jsonify({'error': 'Fetch verified historical rainfall for the selected coordinates before running the assessment.'}), 400

        roof = float(d['roof_area'])
        occupants = int(d['occupants'])
        daily = float(d['daily_use'])
        space = float(d['available_space'])
        budget = float(d['budget'])
        tariff = float(d.get('water_tariff', 0.05))

        runoff = RUNOFF.get(
            d.get('roof_material', 'Concrete'), 0.7
        )

        monthly = [
            float(x)
            for x in d['monthly_rainfall']
        ]

        if (
            len(monthly) != 12
            or any(x < 0 or x > 3000 for x in monthly)
        ):
            raise ValueError(
                'Enter 12 valid monthly rainfall values between 0 and 3000 mm.'
            )

        soil = d.get('soil_type', 'unknown')

        if soil not in ('sandy', 'loam', 'unknown', 'clay', 'rock'):
            soil = 'unknown'

        gw = float(d.get('groundwater_depth', 10))
        infiltration = float(d.get('infiltration_rate', 10))

        if (
            min(roof, occupants, daily, space, budget) <= 0
            or tariff < 0 or gw < 0 or infiltration < 0
        ):
            raise ValueError(
                'Check that building, budget and site values are valid positive numbers.'
            )

        if roof > 100000 or daily > 10000000:
            raise ValueError('Please enter realistic building values.')

    except (KeyError, TypeError, ValueError) as e:
        return jsonify({'error': str(e)}), 400

    annual_rain = sum(monthly)

    monthly_yield = [
        round(roof * x * runoff)
        for x in monthly
    ]

    annual_yield = sum(monthly_yield)
    demand = daily * 365

    coverage = (
        min(100, annual_yield / demand * 100)
        if demand else 0
    )

    options, rejected, target, csp_trace = csp_options(
        budget,
        space,
        annual_yield,
        monthly,
        soil,
        gw,
        infiltration,
        daily,
        tariff,
        0.75
    )

    best = options[0] if options else None

    storage_best = next(
        (o for o in options if o['kind'] == 'storage'), None
    )

    recharge_best = next(
        (o for o in options if o['kind'] == 'recharge'), None
    )

    combined_best = next(
        (o for o in options if o['kind'] == 'combined'), None
    )

    recharge_status = (
        'Potentially suitable for preliminary screening'
        if (
            soil not in ('unknown', 'clay', 'rock')
            and infiltration >= 5
            and gw >= 3
        )
        else (
            'Not recommended / insufficient site evidence '
            'from entered screening values'
        )
    )

    result = {
        'location': location,
        'annual_rainfall_mm': round(annual_rain, 1),
        'monthly_rainfall_mm': monthly,
        'monthly_harvest_l': monthly_yield,
        'annual_harvest_l': round(annual_yield),
        'annual_demand_l': round(demand),
        'coverage_pct': round(coverage, 1),
        'runoff_coefficient': runoff,
        'target_storage_l': round(target),
        'best': best,

        'comparison': {
            'rooftop_storage': storage_best,
            'recharge': recharge_best,
            'combined': combined_best
        },

        'options': options[:12],
        'total_feasible': len(options),
        'rejected_by_constraint': rejected,
        'csp_trace': csp_trace,

        'status': (
            'Feasible options found'
            if best
            else 'No configuration passed the entered constraints'
        ),

        'recharge_screening': recharge_status,

        'site_warning': (
            'Recharge suitability must be confirmed by a qualified '
            'hydrogeologist/engineer using local aquifer, water-quality, '
            'setback and regulatory information. This screening is not an approval.'
        ),

        'data_warning': (
            'Rainfall accuracy depends on the selected source. '
            'Rainfall is based on Open-Meteo historical reanalysis and is modelled grid data, not a local rain-gauge measurement.'
        ),

        'algorithm': (
            'Backtracking CSP enumerates method × tank capacity × filter, '
            'rejects budget/space/site constraints, then compares rooftop '
            'storage, groundwater recharge and combined strategies using '
            'demand coverage, storage fit, soil/infiltration/groundwater '
            'suitability, surplus runoff, affordability and space.'
        )
    }

    with db() as c:
        c.execute(
            '''
            INSERT INTO assessments(
                created_at, location, annual_rain, harvest,
                demand, coverage, recommendation, score,
                latitude, longitude
            )
            VALUES(?,?,?,?,?,?,?,?,?,?)
            ''',
            (
                datetime.now().isoformat(timespec='seconds'),
                location,
                annual_rain,
                annual_yield,
                demand,
                coverage,
                json.dumps(best),
                best['score'] if best else 0,
                d.get('latitude'),
                d.get('longitude')
            )
        )

    return jsonify(result)


# --------------------------------------------------
# HISTORY API
# --------------------------------------------------

@app.route('/api/history')
def history():

    with db() as c:
        rows = c.execute(
            '''
            SELECT id, created_at, location, harvest,
                   demand, coverage, recommendation, score
            FROM assessments
            ORDER BY id DESC
            LIMIT 15
            '''
        ).fetchall()

    return jsonify([dict(r) for r in rows])


# --------------------------------------------------
# HEALTH CHECK
# --------------------------------------------------

@app.route('/api/health')
def health():
    return jsonify({
        'status': 'ok',
        'version': '2.1',
        'database': 'sqlite'
    })


# --------------------------------------------------
# START APPLICATION
# --------------------------------------------------

init_db()

if __name__ == '__main__':
    app.run(
        host='0.0.0.0',
        port=int(os.environ.get('PORT', 5000)),
        debug=False
    )
