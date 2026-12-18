-- Phase 2 Security Migration: allow account-level auth audit events (workspace_id NULL)
-- Safe to run on an existing PostgreSQL database where audit_logs already exists.
ALTER TABLE IF EXISTS audit_logs
    ALTER COLUMN workspace_id DROP NOT NULL;
