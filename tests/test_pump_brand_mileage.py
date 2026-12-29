from smart_analytics import compute_pump_brand_mileage, detect_fuel_brand


def test_detect_fuel_brand_variants():
    assert detect_fuel_brand("Jio-bp Mobility Point") == "Jio-bp"
    assert detect_fuel_brand("Reliance Petrol Pump") == "Jio-bp"
    assert detect_fuel_brand("Shell V-Power Station") == "Shell"
    assert detect_fuel_brand("Nayara Energy Highway") == "Nayara"
    assert detect_fuel_brand("IndianOil COCO", "XP95") == "IndianOil"
    assert detect_fuel_brand("IOCL Ring Rd") == "IndianOil"
    assert detect_fuel_brand("HPCL Auto Care", "Power95") == "HP"
    assert detect_fuel_brand("HP Highway") == "HP"
    assert detect_fuel_brand("Bharat Petroleum", "Speed 97") == "BPCL"
    assert detect_fuel_brand("Local Pump", "Petrol") == "Other"
    assert detect_fuel_brand("My Station", "Petrol", "BPCL") == "BPCL"


def test_burned_tank_attribution_and_mixed_isolation():
    # Chronological fill-ups:
    # 1. Jio-bp (full, baseline)
    # 2. HP (full, closes Jio-bp's tank -> 300 km / 20 L = 15.0 km/L MUST go to Jio-bp!)
    # 3. IndianOil (full, closes HP's tank -> 240 km / 20 L = 12.0 km/L MUST go to HP!)
    # 4. Jio-bp (full, closes IndianOil's tank -> 320 km / 20 L = 16.0 km/L -> Jio-bp still only has 1 cycle so far!)
    # 5. HP (full, closes Jio-bp's 2nd tank -> 300 km / 20 L = 15.0 km/L -> Jio-bp now has 2 cycles @ 15.0 km/L)
    # 6. IndianOil (partial 5 L) + 7. HP (full, closes mixed tank -> MUST NOT pollute pure stats!)
    refuels = [
        {"id": 1, "event_time": "2026-01-01 10:00:00", "odometer_km": 1000, "liters_actual": 25, "price_per_l": 100, "cost_inr": 2500, "effective_cost_inr": 2500, "full_tank": 1, "station": "Jio-bp Ring Rd", "fuel_type": "Petrol"},
        {"id": 2, "event_time": "2026-01-05 10:00:00", "odometer_km": 1300, "liters_actual": 20, "price_per_l": 102, "cost_inr": 2040, "effective_cost_inr": 2040, "full_tank": 1, "station": "HP Auto", "fuel_type": "Petrol", "computed_kml": 15.0, "cycle_distance_km": 300.0, "cycle_liters": 20.0, "cycle_cost_inr": 2040.0},
        {"id": 3, "event_time": "2026-01-10 10:00:00", "odometer_km": 1540, "liters_actual": 20, "price_per_l": 101, "cost_inr": 2020, "effective_cost_inr": 2020, "full_tank": 1, "station": "IndianOil XP95", "fuel_type": "95 E20", "computed_kml": 12.0, "cycle_distance_km": 240.0, "cycle_liters": 20.0, "cycle_cost_inr": 2020.0},
        {"id": 4, "event_time": "2026-01-15 10:00:00", "odometer_km": 1860, "liters_actual": 20, "price_per_l": 100, "cost_inr": 2000, "effective_cost_inr": 2000, "full_tank": 1, "station": "Jio-bp Ring Rd", "fuel_type": "Petrol", "computed_kml": 16.0, "cycle_distance_km": 320.0, "cycle_liters": 20.0, "cycle_cost_inr": 2000.0},
        {"id": 5, "event_time": "2026-01-20 10:00:00", "odometer_km": 2160, "liters_actual": 20, "price_per_l": 102, "cost_inr": 2040, "effective_cost_inr": 2040, "full_tank": 1, "station": "HP Auto", "fuel_type": "Petrol", "computed_kml": 15.0, "cycle_distance_km": 300.0, "cycle_liters": 20.0, "cycle_cost_inr": 2040.0},
        {"id": 6, "event_time": "2026-01-22 10:00:00", "odometer_km": 2210, "liters_actual": 5, "price_per_l": 101, "cost_inr": 505, "effective_cost_inr": 505, "full_tank": 0, "station": "IndianOil XP95", "fuel_type": "95 E20"},
        {"id": 7, "event_time": "2026-01-25 10:00:00", "odometer_km": 2410, "liters_actual": 20, "price_per_l": 102, "cost_inr": 2040, "effective_cost_inr": 2040, "full_tank": 1, "station": "HP Auto", "fuel_type": "Petrol", "computed_kml": 10.0, "cycle_distance_km": 250.0, "cycle_liters": 25.0, "cycle_cost_inr": 2545.0},
    ]

    res = compute_pump_brand_mileage(refuels, [])
    by_brand = {b["brand"]: b for b in res["brand_comparison"]}

    # Jio-bp burned cycles 1->2 (300/20=15.0) and 4->5 (300/20=15.0)
    assert by_brand["Jio-bp"]["cycles_measured"] == 2
    assert by_brand["Jio-bp"]["avg_kml"] == 15.0
    # HP burned cycle 2->3 (240/20=12.0), plus 1 mixed cycle (5->6->7) excluded from pure avg!
    assert by_brand["HP"]["cycles_measured"] == 1
    assert by_brand["HP"]["avg_kml"] == 12.0
    assert by_brand["HP"]["mixed_cycles"] == 1
    assert by_brand["HP"]["sample_status"] == "insufficient"
    # IndianOil burned cycle 3->4 (320/20=16.0) — only 1 pure cycle so NOT crowned winner over Jio-bp!
    assert by_brand["IndianOil"]["cycles_measured"] == 1
    assert by_brand["IndianOil"]["avg_kml"] == 16.0
    assert by_brand["IndianOil"]["sample_status"] == "insufficient"
    # Sole brand with >=2 cycles is Jio-bp -> winner!
    assert by_brand["Jio-bp"]["sample_status"] == "winner"


def test_weighted_average_and_noise_tie():
    refuels = [
        {"id": 1, "event_time": "2026-01-01 10:00:00", "odometer_km": 1000, "liters_actual": 30, "price_per_l": 100, "cost_inr": 3000, "full_tank": 1, "station": "HP One", "fuel_type": "Petrol"},
        {"id": 2, "event_time": "2026-01-05 10:00:00", "odometer_km": 1100, "liters_actual": 10, "price_per_l": 100, "cost_inr": 1000, "full_tank": 1, "station": "HP One", "fuel_type": "Petrol", "computed_kml": 10.0, "cycle_distance_km": 100.0, "cycle_liters": 10.0, "cycle_cost_inr": 1000.0},
        {"id": 3, "event_time": "2026-01-10 10:00:00", "odometer_km": 1700, "liters_actual": 30, "price_per_l": 100, "cost_inr": 3000, "full_tank": 1, "station": "IOCL Two", "fuel_type": "Petrol", "computed_kml": 20.0, "cycle_distance_km": 600.0, "cycle_liters": 30.0, "cycle_cost_inr": 3000.0},
        # Weighted HP avg must be (100+600)/(10+30) = 17.5, NOT naive (10+20)/2 = 15.0!
        {"id": 4, "event_time": "2026-01-15 10:00:00", "odometer_km": 2044, "liters_actual": 20, "price_per_l": 100, "cost_inr": 2000, "full_tank": 1, "station": "IOCL Two", "fuel_type": "Petrol", "computed_kml": 17.2, "cycle_distance_km": 344.0, "cycle_liters": 20.0, "cycle_cost_inr": 2000.0},
        {"id": 5, "event_time": "2026-01-20 10:00:00", "odometer_km": 2392, "liters_actual": 20, "price_per_l": 100, "cost_inr": 2000, "full_tank": 1, "station": "IOCL Two", "fuel_type": "Petrol", "computed_kml": 17.4, "cycle_distance_km": 348.0, "cycle_liters": 20.0, "cycle_cost_inr": 2000.0},
    ]
    res = compute_pump_brand_mileage(refuels, [])
    by_brand = {b["brand"]: b for b in res["brand_comparison"]}
    assert by_brand["HP"]["avg_kml"] == 17.5
    assert by_brand["IndianOil"]["avg_kml"] == 17.3
    # 17.5 vs 17.3 is within 3% noise band -> tie!
    assert by_brand["HP"]["sample_status"] == "tie"
    assert by_brand["IndianOil"]["sample_status"] == "tie"
