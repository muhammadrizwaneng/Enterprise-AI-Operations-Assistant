-- Phase 3.3 Migration: create whatsapp_message_logs table for outbound WhatsApp alert tracking
-- Safe to run multiple times (idempotent).
CREATE TABLE IF NOT EXISTS whatsapp_message_logs (
    id UUID PRIMARY KEY,
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    workflow_id UUID NULL REFERENCES automation_workflows(id) ON DELETE SET NULL,
    execution_id UUID NULL REFERENCES automation_executions(id) ON DELETE SET NULL,
    recipient_phone VARCHAR(32) NOT NULL,
    template_name VARCHAR(120) NOT NULL,
    status VARCHAR(30) NOT NULL,
    external_message_id VARCHAR(120) NULL,
    error_message VARCHAR(300) NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_whatsapp_message_logs_workspace_id
    ON whatsapp_message_logs (workspace_id);
