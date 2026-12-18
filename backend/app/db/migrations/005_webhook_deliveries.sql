-- Phase 3.1B Migration: create webhook_deliveries table for signed outbound webhook tracking
-- Safe to run multiple times (idempotent).
CREATE TABLE IF NOT EXISTS webhook_deliveries (
    id UUID PRIMARY KEY,
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    integration_id UUID NULL REFERENCES integration_connections(id) ON DELETE SET NULL,
    workflow_id UUID NULL REFERENCES automation_workflows(id) ON DELETE SET NULL,
    execution_id UUID NULL REFERENCES automation_executions(id) ON DELETE SET NULL,
    idempotency_key VARCHAR(120) NOT NULL,
    delivery_id VARCHAR(64) NOT NULL,
    event_type VARCHAR(80) NOT NULL,
    status VARCHAR(30) NOT NULL,
    http_status_code INTEGER NULL,
    attempt_number INTEGER NOT NULL DEFAULT 1,
    error_message VARCHAR(300) NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at TIMESTAMPTZ NULL,
    CONSTRAINT uq_webhook_delivery_workspace_idem_attempt
        UNIQUE (workspace_id, idempotency_key, attempt_number)
);

CREATE INDEX IF NOT EXISTS ix_webhook_deliveries_workspace_id
    ON webhook_deliveries (workspace_id);
CREATE INDEX IF NOT EXISTS ix_webhook_deliveries_execution_id
    ON webhook_deliveries (execution_id);
