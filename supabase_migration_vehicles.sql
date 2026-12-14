-- Vehicles (Experimental): fleet register, readings, service history, service plans.
-- Run once in the Supabase SQL editor (or via the sanctioned runner). Idempotent:
-- IF NOT EXISTS throughout, safe to re-run. RLS enabled with no public policies;
-- the backend accesses these tables with the service role only.
--
-- Seed fleet: the vehicles named when the module was commissioned (P09, P10, P13 open
-- trucks, an articulated bus, a minibus, two HOWO ore trucks). Buses and Isuzus beyond
-- these are added in the register by the clerk. Service plans are editable in-app
-- (Vehicles -> Service intervals); defaults below are starting points, not gospel.

CREATE TABLE IF NOT EXISTS vehicles (
    id SERIAL PRIMARY KEY,
    fleet_number TEXT NOT NULL UNIQUE,
    plate TEXT,
    make_model TEXT,
    vehicle_type TEXT NOT NULL,
    department TEXT,
    driver_id BIGINT REFERENCES drivers(id) ON DELETE SET NULL,
    status TEXT NOT NULL DEFAULT 'active',
    licence_expiry DATE,
    roadworthy_expiry DATE,
    notes TEXT,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    updated_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS vehicle_readings (
    id SERIAL PRIMARY KEY,
    vehicle_id BIGINT NOT NULL REFERENCES vehicles(id) ON DELETE CASCADE,
    reading_date DATE NOT NULL,
    odometer_km NUMERIC,
    engine_hours NUMERIC,
    recorded_by TEXT,
    notes TEXT,
    created_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS vehicle_services (
    id SERIAL PRIMARY KEY,
    vehicle_id BIGINT NOT NULL REFERENCES vehicles(id) ON DELETE CASCADE,
    service_date DATE NOT NULL,
    odometer_km NUMERIC,
    engine_hours NUMERIC,
    description TEXT,
    created_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS vehicle_service_plans (
    id SERIAL PRIMARY KEY,
    vehicle_type TEXT NOT NULL UNIQUE,
    service_km_interval NUMERIC,
    service_hours_interval NUMERIC,
    service_months_interval INTEGER,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    updated_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_vehicles_status ON vehicles(status);
CREATE INDEX IF NOT EXISTS idx_vehicles_type ON vehicles(vehicle_type);
CREATE INDEX IF NOT EXISTS idx_vehicle_readings_vehicle ON vehicle_readings(vehicle_id, reading_date DESC);
CREATE INDEX IF NOT EXISTS idx_vehicle_services_vehicle ON vehicle_services(vehicle_id, service_date DESC);

ALTER TABLE vehicles ENABLE ROW LEVEL SECURITY;
ALTER TABLE vehicle_readings ENABLE ROW LEVEL SECURITY;
ALTER TABLE vehicle_services ENABLE ROW LEVEL SECURITY;
ALTER TABLE vehicle_service_plans ENABLE ROW LEVEL SECURITY;

INSERT INTO vehicle_service_plans (vehicle_type, service_km_interval, service_hours_interval, service_months_interval) VALUES
    ('Open truck',    10000, 500, 6),
    ('Light vehicle', 10000, 500, 6),
    ('Bus',           10000, 500, 6),
    ('Minibus',       10000, 500, 6),
    ('Ore truck',     10000, 400, 3)
ON CONFLICT (vehicle_type) DO NOTHING;

INSERT INTO vehicles (fleet_number, vehicle_type, make_model, department, status) VALUES
    ('P09', 'Open truck', NULL, 'Engineering', 'active'),
    ('P10', 'Open truck', NULL, 'Engineering', 'active'),
    ('P13', 'Open truck', NULL, 'Engineering', 'active'),
    ('Articulated bus', 'Bus', 'Articulated bus', 'Engineering', 'active'),
    ('Minibus', 'Minibus', NULL, 'Engineering', 'active'),
    ('HOWO 1', 'Ore truck', 'HOWO tipper', 'Engineering', 'active'),
    ('HOWO 2', 'Ore truck', 'HOWO tipper', 'Engineering', 'active')
ON CONFLICT (fleet_number) DO NOTHING;
