-- Migration: 20261221_revoke_anon_write_privileges.sql
-- Purpose: Defense-in-depth hardening revoking default write, TRUNCATE, TRIGGER, and REFERENCES
--          privileges from anon and authenticated roles on all public AIIM tables, and scoping
--          public SELECT RLS policies explicitly to anon, authenticated.
-- Safety: Idempotent; read-only frontend access and service_role ingestion writes remain intact.

BEGIN;

REVOKE INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER
    ON TABLE public.incidents, public.edges, public.daily_source_stats
    FROM anon, authenticated;

DROP POLICY IF EXISTS "Allow public read access to incidents" ON public.incidents;
CREATE POLICY "Allow public read access to incidents"
    ON public.incidents
    FOR SELECT
    TO anon, authenticated
    USING (true);

DROP POLICY IF EXISTS "Allow public read access to edges" ON public.edges;
CREATE POLICY "Allow public read access to edges"
    ON public.edges
    FOR SELECT
    TO anon, authenticated
    USING (true);

COMMIT;
