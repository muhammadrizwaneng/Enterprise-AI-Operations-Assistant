-- Phase 2.2 Security Migration: add token_version to platform_accounts for token revocation
-- Safe to run multiple times on existing PostgreSQL databases.
ALTER TABLE IF EXISTS platform_accounts
    ADD COLUMN IF NOT EXISTS token_version INTEGER NOT NULL DEFAULT 1;
