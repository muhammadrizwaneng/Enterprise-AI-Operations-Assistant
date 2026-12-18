-- Phase 2.2 Security Migration: PostgreSQL-level append-only immutability on audit_logs
-- Prevents UPDATE and DELETE operations even when bypassing SQLAlchemy ORM.
-- Safe to run multiple times (idempotent).
-- Note: PostgreSQL superusers and table owners can still disable/drop triggers;
-- in production, run the application as a non-owner role with REVOKE UPDATE, DELETE, TRUNCATE ON audit_logs.

CREATE OR REPLACE FUNCTION prevent_audit_logs_mutation()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'audit_logs is append-only; % operations are prohibited', TG_OP
        USING ERRCODE = '42501';
END;
$$;

DROP TRIGGER IF EXISTS trg_audit_logs_immutable ON audit_logs;

CREATE TRIGGER trg_audit_logs_immutable
    BEFORE UPDATE OR DELETE ON audit_logs
    FOR EACH ROW
    EXECUTE FUNCTION prevent_audit_logs_mutation();
