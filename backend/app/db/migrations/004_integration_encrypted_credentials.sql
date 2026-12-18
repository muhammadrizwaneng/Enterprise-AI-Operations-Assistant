-- Phase 3.1A Migration: add encrypted credential columns to integration_connections
-- Safe to run multiple times (idempotent).
ALTER TABLE IF EXISTS integration_connections
    ADD COLUMN IF NOT EXISTS encrypted_credentials TEXT NULL,
    ADD COLUMN IF NOT EXISTS credential_key_version VARCHAR(20) NULL,
    ADD COLUMN IF NOT EXISTS credentials_updated_at TIMESTAMPTZ NULL;
