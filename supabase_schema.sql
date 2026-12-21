-- ==============================================================================
-- GLOBAL AI INCIDENT MONITOR - SUPABASE POSTGRESQL SCHEMA
-- Supports 100% free hosting with hybrid JSONB columns for 0-friction schema expansion
-- ==============================================================================

-- 1. Create Core Incidents Table
CREATE TABLE IF NOT EXISTS incidents (
    incident_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    full_text TEXT,
    date DATE NOT NULL,
    verification_status TEXT,
    severity TEXT,
    
    -- Data Provider Origin Telemetry (RSS, GDELT, ArXiv, AIID)
    source_type TEXT DEFAULT 'google_news_rss',
    
    -- Estimated Financial Damage in USD (e.g. 1500000000 = $1.5B)
    financial_damage_usd NUMERIC DEFAULT 0,
    
    -- Hybrid JSONB Column for flexible taxonomy metadata (MIT, AIID, CSET, EU AI Act, NatSec)
    taxonomy JSONB NOT NULL DEFAULT '{}'::jsonb,
    
    confidence_scores JSONB NOT NULL DEFAULT '{}'::jsonb,
    geographic_scope TEXT[] DEFAULT '{}',
    affected_parties TEXT[] DEFAULT '{}',
    source_urls TEXT[] DEFAULT '{}',
    related_incidents TEXT[] DEFAULT '{}',
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);

-- Ensure columns exist if table was created previously
ALTER TABLE incidents ADD COLUMN IF NOT EXISTS source_type TEXT DEFAULT 'google_news_rss';
ALTER TABLE incidents ADD COLUMN IF NOT EXISTS financial_damage_usd NUMERIC DEFAULT 0;

-- 2. Create Knowledge Graph Edges Table
CREATE TABLE IF NOT EXISTS edges (
    edge_id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL REFERENCES incidents(incident_id) ON DELETE CASCADE,
    target_id TEXT NOT NULL REFERENCES incidents(incident_id) ON DELETE CASCADE,
    relation_type TEXT NOT NULL,
    description TEXT,
    confidence NUMERIC DEFAULT 0.90,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);

-- 3. Create Daily Source Telemetry & Ingestion Statistics Table
CREATE TABLE IF NOT EXISTS daily_source_stats (
    stat_date DATE PRIMARY KEY,
    rss_count INTEGER DEFAULT 0,
    gdelt_count INTEGER DEFAULT 0,
    arxiv_count INTEGER DEFAULT 0,
    aiid_count INTEGER DEFAULT 0,
    total_fetched INTEGER DEFAULT 0,
    passed_filter INTEGER DEFAULT 0,
    extracted_incidents INTEGER DEFAULT 0,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);

-- 4. Enable Row Level Security (RLS)
ALTER TABLE incidents ENABLE ROW LEVEL SECURITY;
ALTER TABLE edges ENABLE ROW LEVEL SECURITY;
ALTER TABLE daily_source_stats ENABLE ROW LEVEL SECURITY;

-- 5. Create RLS Policies & Column-Level Grants (Airtight & Idempotent)
-- Public 'anon' users can ONLY perform SELECT queries on public UI columns (excluding raw full_text).
-- Explicitly revoke all write/DDL/TRUNCATE privileges from anon and authenticated for defense-in-depth.
REVOKE INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER ON TABLE incidents, edges, daily_source_stats FROM anon, authenticated;

DROP POLICY IF EXISTS "Allow public read access to incidents" ON incidents;
CREATE POLICY "Allow public read access to incidents" ON incidents FOR SELECT TO anon, authenticated USING (true);

-- Revoke whole-table SELECT on incidents and grant only UI columns
REVOKE SELECT ON TABLE incidents FROM anon, authenticated;
GRANT SELECT (
    incident_id,
    title,
    summary,
    date,
    verification_status,
    severity,
    source_type,
    financial_damage_usd,
    taxonomy,
    confidence_scores,
    geographic_scope,
    affected_parties,
    source_urls,
    related_incidents,
    created_at
) ON TABLE incidents TO anon, authenticated;

DROP POLICY IF EXISTS "Allow public read access to edges" ON edges;
CREATE POLICY "Allow public read access to edges" ON edges FOR SELECT TO anon, authenticated USING (true);

-- daily_source_stats is internal ingestion telemetry: Revoke public access
DROP POLICY IF EXISTS "Allow public read access to daily_source_stats" ON daily_source_stats;
REVOKE SELECT ON TABLE daily_source_stats FROM anon, authenticated;

-- Explicit Service Role Full Access (Admin ingestion scripts using SUPABASE_SECRET_KEY)
DROP POLICY IF EXISTS "Allow service role full access to incidents" ON incidents;
CREATE POLICY "Allow service role full access to incidents" ON incidents FOR ALL TO service_role USING (true) WITH CHECK (true);

DROP POLICY IF EXISTS "Allow service role full access to edges" ON edges;
CREATE POLICY "Allow service role full access to edges" ON edges FOR ALL TO service_role USING (true) WITH CHECK (true);

DROP POLICY IF EXISTS "Allow service role full access to daily_source_stats" ON daily_source_stats;
CREATE POLICY "Allow service role full access to daily_source_stats" ON daily_source_stats FOR ALL TO service_role USING (true) WITH CHECK (true);
