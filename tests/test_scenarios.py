"""Repeatable smoke scenarios for RainWise AI decision routes."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as rainwise

BASE = {
    "location":"Bengaluru","roof_material":"Concrete","roof_area":120,
    "occupants":4,"daily_use":500,"water_tariff":0.05,
    "available_space":12,"budget":60000,"latitude":12.9716,"longitude":77.5946,
    "monthly_rainfall":[20,20,30,50,100,120,140,130,110,80,30,20],
    "soil_type":"loam","groundwater_depth":8,"infiltration_rate":30
}

def run_case(**changes):
    payload={**BASE, **changes}
    with rainwise.app.test_client() as client:
        response=client.post('/api/analyze', json=payload)
        assert response.status_code == 200, response.get_json()
        return response.get_json()

def test_large_roof_storage_case():
    d=run_case(roof_area=500, daily_use=900, soil_type='clay', infiltration_rate=1, available_space=30, budget=200000)
    assert d['comparison']['rooftop_storage'] is not None

def test_recharge_site_case():
    d=run_case(roof_area=180, daily_use=250, soil_type='sandy', infiltration_rate=180, groundwater_depth=8, available_space=100, budget=150000)
    assert d['comparison']['recharge'] is not None

def test_low_budget_case():
    d=run_case(budget=1000)
    assert d['total_feasible'] == 0

def test_poor_infiltration_blocks_recharge():
    d=run_case(soil_type='clay', infiltration_rate=1, groundwater_depth=2, available_space=100, budget=150000)
    assert d['comparison']['recharge'] is None

def test_invalid_input_rejected():
    payload={**BASE, "roof_area":-10}
    with rainwise.app.test_client() as client:
        response=client.post('/api/analyze', json=payload)
        assert response.status_code == 400
