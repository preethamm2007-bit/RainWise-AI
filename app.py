
from flask import Flask, render_template, request, jsonify
import sqlite3
import json
import os
import math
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

# Fallback monthly climatology values (mm/month).
# These are DEMO assumptions, not measured live data.
DEMO_RAINFALL = {
    'Bengaluru': [2, 7, 18, 48, 108, 108, 113, 137, 187, 168, 48, 11],
    'Chennai': [25, 12, 14, 22, 45, 55, 102, 140, 160, 280, 350, 140],
    'Mumbai': [1, 1, 0, 1, 12, 523, 800, 530, 350, 90, 20, 5],
    'Delhi': [20, 20, 15, 10, 20, 80, 210, 230, 120, 15, 5, 10],
    'Hyderabad': [5, 8, 15, 20, 35, 110, 170, 180, 160, 90, 25, 8],
    'Kochi': [22, 25, 45, 120, 280, 650, 550, 350, 300, 300, 150, 45],
    'Other': [5, 10, 20, 40, 80, 120, 140, 130, 110, 80, 30, 10]
}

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

# Indicative demonstration costs in INR.
# Replace with local quotations before real installation.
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

def monthly_rainfall(lat, lon):
    """
    Fetch historical daily precipitation from Open-Meteo
    and calculate average monthly rainfall totals.
    """

    end = date.today() - timedelta(days=6)
    start = end - timedelta(days=365 * 5)

    q = urllib.parse.urlencode({
        'latitude': lat,
        'longitude': lon,
        'start_date': start.isoformat(),
        'end_date': end.isoformat(),
        'daily': 'precipitation_sum',
        'timezone': 'auto'
    })

    url = 'https://archive-api.open-meteo.com/v1/archive?' + q

    req = urllib.request.Request(
        url,
        headers={
            'User-Agent': 'RainWiseAI/2.0 (educational prototype)'
        }
    )

    with urllib.request.urlopen(req, timeout=8) as r:
        data = json.loads(r.read().decode())

    dates = data.get('daily', {}).get('time', [])
    vals = data.get('daily', {}).get('precipitation_sum', [])

    sums = [0.0] * 12
    years = [0] * 12
    buckets = {}

    for ds, v in zip(dates, vals):
        if v is None:
            continue

        y, m = map(int, ds[:7].split('-'))
        buckets.setdefault((y, m), 0.0)
        buckets[(y, m)] += float(v)

    for (y, m), v in buckets.items():
        sums[m - 1] += v
        years[m - 1] += 1

    if not all(years):
        raise ValueError('Incomplete historical rainfall response')

    monthly = [
        round(sums[i] / years[i], 1)
        for i in range(12)
    ]

    year_count = len(set(y for y, m in buckets))

    source = (
        'Open-Meteo historical archive: average monthly '
        f'totals across {year_count} available years'
    )

    return monthly, source


# --------------------------------------------------
# CSP RECOMMENDATION ENGINE
# --------------------------------------------------

def csp_options(
    budget,
    space,
    harvest,
    monthly,
    soil,
    gw_depth,
    infiltration,
    demand_daily,
    tariff,
    water_fraction
):
    """
    Enumerate feasible method/tank/filter combinations.
    Compare storage, recharge and combined strategies.
    """

    feasible = []

    rejected = {
        k: 0 for k in [
            'budget',
            'space',
            'soil / recharge',
            'storage / demand',
            'other'
        ]
    }

    annual_demand = demand_daily * 365

    target = max(
        500,
        min(
            10000,
            demand_daily * 30,
            max(500, harvest * 0.20)
        )
    )

    soil_fit = {
        'sandy': 1.0,
        'loam': 0.78,
        'unknown': 0.45,
        'clay': 0.10,
        'rock': 0.18
    }.get(soil, 0.45)

    infiltration_fit = min(
        1.0,
        max(0.0, infiltration) / 100.0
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
        1.0,
        harvest / max(annual_demand, 1)
    )

    surplus_ratio = max(
        0.0,
        harvest - annual_demand
    ) / max(harvest, 1)

    peak_month = max(monthly) if monthly else 0

    for method in METHODS:
        for tank in TANKS:
            for filt in FILTERS:

                cost = (
                    method['base']
                    + filt['cost']
                    + tank * 2.8
                )

                footprint = (
                    method['space']
                    + filt['space']
                    + tank / 3500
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

                storage_fit = min(
                    1.0,
                    tank / max(target, 1)
                )

                affordability = max(
                    0,
                    1 - cost / max(budget, 1)
                )

                space_fit = max(
                    0,
                    1 - footprint / max(space, 0.1)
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

                usable = min(
                    harvest,
                    annual_demand,
                    tank * 12
                )

                annual_savings = (
                    usable * tariff * water_fraction
                    if method['kind'] in ('storage', 'combined')
                    else 0
                )

                annual_maintenance = cost * 0.03

                payback = (
                    cost / max(
                        annual_savings - annual_maintenance,
                        1
                    )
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
                    'recharge_site_score': round(
                        recharge_site_fit * 100,
                        1
                    ),
                    'caveat': (
                        'Indicative planning estimate; '
                        'verify local rates and engineering design.'
                    )
                })

    feasible.sort(
        key=lambda x: x['score'],
        reverse=True
    )

    return feasible, rejected, target


# --------------------------------------------------
# HOME PAGE
# --------------------------------------------------

@app.route('/')
def index():
    return render_template(
        'index.html',
        locations=list(DEMO_RAINFALL.keys()),
        months=MONTHS
    )


# --------------------------------------------------
# RAINFALL API
# --------------------------------------------------

@app.route('/api/rainfall', methods=['POST'])
def rainfall():

    d = request.get_json(force=True)
    loc = d.get('location', 'Bengaluru')

    try:
        lat = float(d['latitude'])
        lon = float(d['longitude'])

        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError('Invalid coordinates')

        vals, source = monthly_rainfall(lat, lon)

        return jsonify({
            'monthly_mm': vals,
            'annual_mm': round(sum(vals), 1),
            'source': source,
            'verified_source': True
        })

    except Exception as e:

        app.logger.warning(
            'Historical rainfall unavailable: %s',
            str(e)
        )

        vals = DEMO_RAINFALL.get(
            loc,
            DEMO_RAINFALL['Other']
        )

        return jsonify({
            'monthly_mm': vals,
            'annual_mm': sum(vals),
            'source': (
                'Built-in illustrative demo profile; '
                'enter coordinates and retry to attempt '
                'Open-Meteo historical data.'
            ),
            'verified_source': False
        })


# --------------------------------------------------
# LIVE WEATHER API WITH CACHING
# --------------------------------------------------

WEATHER_CACHE = {}
WEATHER_ERROR_CACHE = {}

WEATHER_CACHE_SECONDS = 600
WEATHER_ERROR_CACHE_SECONDS = 60


@app.route('/api/weather', methods=['POST'])
def weather():

    cache_key = None

    try:
        d = request.get_json(force=True)

        lat = float(d['latitude'])
        lon = float(d['longitude'])

        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            return jsonify({
                'error': 'Invalid coordinates.'
            }), 400

        # Round coordinates to avoid duplicate cache entries.
        cache_key = (
            round(lat, 3),
            round(lon, 3)
        )

        now = time.time()

        # Return fresh successful cached data.
        cached = WEATHER_CACHE.get(cache_key)

        if cached and now - cached['time'] < WEATHER_CACHE_SECONDS:

            result = dict(cached['data'])
            result['cached'] = True

            return jsonify(result)

        # Avoid repeatedly calling the provider after an error.
        error_cached = WEATHER_ERROR_CACHE.get(cache_key)

        if (
            error_cached
            and now - error_cached['time']
            < WEATHER_ERROR_CACHE_SECONDS
        ):

            # If previous successful weather data exists,
            # return it instead of showing an error.
            if cached:

                result = dict(cached['data'])
                result['cached'] = True
                result['stale'] = True
                result['message'] = (
                    'Showing previously fetched weather because '
                    'the weather provider is temporarily unavailable.'
                )

                return jsonify(result)

            return jsonify({
                'error': error_cached['message'],
                'cached_error': True
            }), error_cached['status']

        params = urllib.parse.urlencode({
            'latitude': lat,
            'longitude': lon,
            'current': (
                'temperature_2m,relative_humidity_2m,precipitation,'
                'rain,showers,weather_code,wind_speed_10m'
            ),
            'daily': (
                'precipitation_sum,rain_sum,'
                'precipitation_probability_max,'
                'temperature_2m_max,temperature_2m_min'
            ),
            'forecast_days': 7,
            'timezone': 'auto'
        })

        url = (
            'https://api.open-meteo.com/v1/forecast?'
            + params
        )

        req = urllib.request.Request(
            url,
            headers={
                'User-Agent': 'RainWiseAI/3.0'
            }
        )

        with urllib.request.urlopen(req, timeout=20) as response:
            data = json.loads(response.read().decode())

        result = {
            'source': 'Open-Meteo Forecast API',
            'timezone': data.get('timezone'),
            'current': data.get('current', {}),
            'daily': data.get('daily', {}),
            'cached': False
        }

        WEATHER_CACHE[cache_key] = {
            'time': time.time(),
            'data': result
        }

        WEATHER_ERROR_CACHE.pop(cache_key, None)

        return jsonify(result)

    except urllib.error.HTTPError as e:

        app.logger.warning(
            'Open-Meteo HTTP error: %s %s',
            e.code,
            e.reason
        )

        message = (
            'Weather provider rate limit reached. '
            'Please wait a minute and try again.'
            if e.code == 429
            else 'Weather provider returned an error.'
        )

        status = 429 if e.code == 429 else 502

        if cache_key is not None:

            WEATHER_ERROR_CACHE[cache_key] = {
                'time': time.time(),
                'message': message,
                'status': status
            }

            # Use old successful data if available.
            cached = WEATHER_CACHE.get(cache_key)

            if cached:

                result = dict(cached['data'])
                result['cached'] = True
                result['stale'] = True
                result['message'] = (
                    'Showing previously fetched weather because '
                    'the weather provider is temporarily unavailable.'
                )

                return jsonify(result)

        return jsonify({
            'error': message
        }), status

    except urllib.error.URLError as e:

        app.logger.warning(
            'Open-Meteo network error: %s',
            str(e)
        )

        message = (
            'Could not connect to the weather provider. '
            'Please try again later.'
        )

        if cache_key is not None:

            WEATHER_ERROR_CACHE[cache_key] = {
                'time': time.time(),
                'message': message,
                'status': 502
            }

            cached = WEATHER_CACHE.get(cache_key)

            if cached:

                result = dict(cached['data'])
                result['cached'] = True
                result['stale'] = True
                result['message'] = message

                return jsonify(result)

        return jsonify({
            'error': message
        }), 502

    except (KeyError, TypeError, ValueError):

        return jsonify({
            'error': 'Please provide valid latitude and longitude.'
        }), 400

    except Exception as e:

        app.logger.exception(
            'Unexpected weather endpoint error: %s',
            str(e)
        )

        if cache_key is not None:

            cached = WEATHER_CACHE.get(cache_key)

            if cached:

                result = dict(cached['data'])
                result['cached'] = True
                result['stale'] = True

                return jsonify(result)

        return jsonify({
            'error': 'Unable to fetch live weather. Please try again.'
        }), 502


# --------------------------------------------------
# RAINWATER HARVESTING ANALYSIS API
# --------------------------------------------------

@app.route('/api/analyze', methods=['POST'])
def analyze():

    d = request.get_json(force=True)

    try:
        location = str(
            d.get('location', 'Bengaluru')
        )[:100]

        roof = float(d['roof_area'])
        occupants = int(d['occupants'])
        daily = float(d['daily_use'])
        space = float(d['available_space'])
        budget = float(d['budget'])
        tariff = float(d.get('water_tariff', 0.05))

        runoff = RUNOFF.get(
            d.get('roof_material', 'Concrete'),
            0.7
        )

        monthly = [
            float(x)
            for x in d.get(
                'monthly_rainfall',
                DEMO_RAINFALL.get(
                    location,
                    DEMO_RAINFALL['Other']
                )
            )
        ]

        if (
            len(monthly) != 12
            or any(x < 0 or x > 3000 for x in monthly)
        ):
            raise ValueError(
                'Enter 12 valid monthly rainfall values '
                'between 0 and 3000 mm.'
            )

        soil = d.get('soil_type', 'unknown')

        soil = (
            soil
            if soil in ('sandy', 'loam', 'unknown', 'clay', 'rock')
            else 'unknown'
        )

        gw = float(d.get('groundwater_depth', 10))
        infiltration = float(d.get('infiltration_rate', 10))

        if (
            min(roof, occupants, daily, space, budget) <= 0
            or tariff < 0
            or gw < 0
            or infiltration < 0
        ):
            raise ValueError(
                'Check that building, budget and site values '
                'are valid positive numbers.'
            )

        if roof > 100000 or daily > 10000000:
            raise ValueError(
                'Please enter realistic building values.'
            )

    except (KeyError, TypeError, ValueError) as e:

        return jsonify({
            'error': str(e)
        }), 400

    annual_rain = sum(monthly)

    monthly_yield = [
        round(roof * x * runoff)
        for x in monthly
    ]

    annual_yield = sum(monthly_yield)
    demand = daily * 365

    coverage = (
        min(100, annual_yield / demand * 100)
        if demand
        else 0
    )

    options, rejected, target = csp_options(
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
        (o for o in options if o['kind'] == 'storage'),
        None
    )

    recharge_best = next(
        (o for o in options if o['kind'] == 'recharge'),
        None
    )

    combined_best = next(
        (o for o in options if o['kind'] == 'combined'),
        None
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
            'If using demo values, results are illustrative, not site measurements.'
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
                created_at,
                location,
                annual_rain,
                harvest,
                demand,
                coverage,
                recommendation,
                score,
                latitude,
                longitude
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
# ASSESSMENT HISTORY API
# --------------------------------------------------

@app.route('/api/history')
def history():

    with db() as c:

        rows = c.execute(
            '''
            SELECT
                id,
                created_at,
                location,
                harvest,
                demand,
                coverage,
                recommendation,
                score
            FROM assessments
            ORDER BY id DESC
            LIMIT 15
            '''
        ).fetchall()

    return jsonify([
        dict(r) for r in rows
    ])


# --------------------------------------------------
# HEALTH CHECK API
# --------------------------------------------------

@app.route('/api/health')
def health():

    return jsonify({
        'status': 'ok',
        'version': '2.0',
        'database': 'sqlite'
    })


# --------------------------------------------------
# INITIALIZE DATABASE AND START APP
# --------------------------------------------------

init_db()

if __name__ == '__main__':

    app.run(
        host='0.0.0.0',
        port=int(os.environ.get('PORT', 5000)),
        debug=False
    )
