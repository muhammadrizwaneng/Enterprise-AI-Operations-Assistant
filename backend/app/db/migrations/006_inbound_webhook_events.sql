-- Phase 3.2 Migration: create inbound_webhook_events table for durable, idempotent inbound webhook ingestion
-- Safe to run multiple times (idempotent).
CREATE TABLE IF NOT EXISTS inbound_webhook_events (
    id UUID PRIMARY KEY,
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    integration_id UUID NULL REFERENCES integration_connections(id) ON DELETE SET NULL,
    endpoint_id VARCHAR(64) NOT NULL,
    delivery_id VARCHAR(120) NOT NULL,
    event_type VARCHAR(80) NOT NULL,
    idempotency_key VARCHAR(160) NOT NULL,
    status VARCHAR(30) NOT NULL DEFAULT 'received',
    payload_sanitized JSON NOT NULL DEFAULT '{}'::json,
    payload_sha256 VARCHAR(64) NOT NULL,
    workflow_id UUID NULL REFERENCES automation_workflows(id) ON DELETE SET NULL,
    execution_id UUID NULL REFERENCES automation_executions(id) ON DELETE SET NULL,
    attempt_count INTEGER NOT NULL DEFAULT 1,
    error_message VARCHAR(300) NULL,
    received_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    processed_at TIMESTAMPTZ NULL,
    CONSTRAINT uq_inbound_webhook_workspace_delivery
        UNIQUE (workspace_id, delivery_id)
);

CREATE INDEX IF NOT EXISTS ix_inbound_webhook_events_workspace_id
    ON inbound_webhook_events (workspace_id);
CREATE INDEX IF NOT EXISTS ix_inbound_webhook_events_integration_id
    ON inbound_webhook_events (integration_id);
CREATE INDEX IF NOT EXISTS ix_inbound_webhook_events_endpoint_id
    ON inbound_webhook_events (endpoint_id);
