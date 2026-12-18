"""Create database tables from SQLAlchemy models."""

from app.db.base import Base
from app.db.session import engine

# Import models so they register with Base.metadata
from app.models import (  # noqa: F401
    AnalysisReport,
    AuditLog,
    AutomationExecution,
    AutomationWorkflow,
    BusinessProfile,
    BusinessRecord,
    Conversation,
    Customer,
    DataImportJob,
    DocumentEmbedding,
    InboundWebhookEvent,
    IntegrationConnection,
    Message,
    Order,
    OrderItem,
    Payment,
    PlatformAccount,
    Product,
    Role,
    SupportTicket,
    TenantDocument,
    TenantDocumentChunk,
    User,
    WebhookDelivery,
    Workspace,
    WorkspaceMembership,
)


def init_db() -> None:
    """Create all tables if they do not already exist."""
    Base.metadata.create_all(bind=engine)


if __name__ == "__main__":
    init_db()
    print("Database tables created successfully.")
