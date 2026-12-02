-- Migration 023 — Multi-project (glideproduction + seoai-479305) & multi-region keys
--
-- Fixes two structural limits:
--   1. Only one GCP project (seoai-479305) was tracked; we now monitor both
--      glideproduction (Prod) and seoai-479305 (Dev).
--   2. registered_services had UNIQUE (service_name), service_health had
--      UNIQUE (service_name, collected_at), and scheduler_jobs had UNIQUE (scheduler_name).
--      That collapsed same-named jobs/services across regions or projects into one row
--      and left stale regions when a job was deleted in one region (e.g. us-central1)
--      and recreated in another (e.g. asia-south1).
--
-- Idempotent. Existing GCP rows default to 'seoai-479305'; AWS rows keep ''.

-- 1. registered_services
ALTER TABLE control_tower.registered_services
    ADD COLUMN IF NOT EXISTS gcp_project TEXT NOT NULL DEFAULT '';

UPDATE control_tower.registered_services
SET gcp_project = 'seoai-479305'
WHERE cloud = 'gcp' AND gcp_project = '';

ALTER TABLE control_tower.registered_services
    DROP CONSTRAINT IF EXISTS registered_services_service_name_key;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'registered_services_project_name_platform_region_key'
    ) THEN
        ALTER TABLE control_tower.registered_services
            ADD CONSTRAINT registered_services_project_name_platform_region_key
            UNIQUE (gcp_project, service_name, platform, region);
    END IF;
END $$;

-- 2. service_health
ALTER TABLE control_tower.service_health
    ADD COLUMN IF NOT EXISTS gcp_project TEXT NOT NULL DEFAULT '';

UPDATE control_tower.service_health
SET gcp_project = 'seoai-479305'
WHERE platform IN ('cloud_run_service', 'cloud_run_job') AND gcp_project = '';

ALTER TABLE control_tower.service_health
    DROP CONSTRAINT IF EXISTS service_health_service_name_collected_at_key;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'service_health_project_name_platform_region_collected_key'
    ) THEN
        ALTER TABLE control_tower.service_health
            ADD CONSTRAINT service_health_project_name_platform_region_collected_key
            UNIQUE (gcp_project, service_name, platform, region, collected_at);
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_service_health_proj_svc_reg_collected
    ON control_tower.service_health (gcp_project, service_name, region, collected_at DESC);

-- 3. scheduler_jobs
ALTER TABLE control_tower.scheduler_jobs
    ADD COLUMN IF NOT EXISTS gcp_project TEXT NOT NULL DEFAULT '';

UPDATE control_tower.scheduler_jobs
SET gcp_project = 'seoai-479305'
WHERE gcp_project = '';

ALTER TABLE control_tower.scheduler_jobs
    DROP CONSTRAINT IF EXISTS scheduler_jobs_scheduler_name_key;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'scheduler_jobs_project_name_region_key'
    ) THEN
        ALTER TABLE control_tower.scheduler_jobs
            ADD CONSTRAINT scheduler_jobs_project_name_region_key
            UNIQUE (gcp_project, scheduler_name, region);
    END IF;
END $$;
