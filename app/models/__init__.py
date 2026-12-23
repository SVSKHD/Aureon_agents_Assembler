"""Import every model module here so Base.metadata is complete for Alembic."""

from app.models import (  # noqa: F401  (registers trading/dhan/mt5 tables)
    brokers,
    stock_signals,
    trading,
)
from app.models.agents import Agent, AgentLog, AgentRun, ScheduledJob
from app.models.ai import Conversation, Message, ModelInventory
from app.models.app_settings import AppSetting
from app.models.approvals import (
    ApprovalArtifact,
    ApprovalEvent,
    ApprovalPolicy,
    ApprovalRequest,
)
from app.models.auth import AuditEvent, Role, User, UserSession
from app.models.devops import (
    Deployment,
    DeploymentStage,
    DevopsEvent,
    NotificationPrefs,
    NotificationRead,
    RepoEvent,
    Service,
    ServiceSnapshot,
)
from app.models.finance import FinanceAttachment, FinanceIdentity, FinanceTombstone
from app.models.fitness import (
    FitnessAiInvocation,
    FitnessAiPreferences,
    FitnessExercise,
    FitnessSession,
    FitnessSet,
)
from app.models.github import (
    GitHubConnection,
    GitHubIssueLink,
    GitHubRepository,
    GitHubSyncRun,
    GitHubTrackedOperation,
    GitHubWebhookEvent,
    GitHubWorkflowJob,
    GitHubWorkflowRun,
)
from app.models.imaging import GeneratedAsset, ImageJob
from app.models.model_calls import ModelCall
from app.models.music import (
    MusicApiKey,
    MusicClient,
    MusicRenderJob,
    MusicTrack,
    MusicTrackUsage,
)
from app.models.orch import OrchEvent, OrchStep, OrchTask, OrchWorkflow, OrchWorkflowVersion
from app.models.places import Place, SuggestionRun, Trip, TripStop
from app.models.plugins import Plugin, PluginExecution, PluginVersion
from app.models.repairs import Incident, RepairTask
from app.models.reviews import Review

__all__ = [
    "Agent",
    "AgentLog",
    "AgentRun",
    "AppSetting",
    "ApprovalArtifact",
    "ApprovalEvent",
    "ApprovalPolicy",
    "ApprovalRequest",
    "AuditEvent",
    "Conversation",
    "Deployment",
    "DeploymentStage",
    "DevopsEvent",
    "FinanceAttachment",
    "FinanceIdentity",
    "FinanceTombstone",
    "FitnessAiInvocation",
    "FitnessAiPreferences",
    "FitnessExercise",
    "FitnessSession",
    "FitnessSet",
    "GeneratedAsset",
    "GitHubConnection",
    "GitHubIssueLink",
    "GitHubRepository",
    "GitHubSyncRun",
    "GitHubTrackedOperation",
    "GitHubWebhookEvent",
    "GitHubWorkflowJob",
    "GitHubWorkflowRun",
    "ImageJob",
    "Incident",
    "Message",
    "ModelCall",
    "ModelInventory",
    "MusicApiKey",
    "MusicClient",
    "MusicRenderJob",
    "MusicTrack",
    "MusicTrackUsage",
    "NotificationPrefs",
    "NotificationRead",
    "OrchEvent",
    "OrchStep",
    "OrchTask",
    "OrchWorkflow",
    "OrchWorkflowVersion",
    "Place",
    "Plugin",
    "PluginExecution",
    "PluginVersion",
    "RepairTask",
    "RepoEvent",
    "Review",
    "Role",
    "ScheduledJob",
    "Service",
    "ServiceSnapshot",
    "SuggestionRun",
    "Trip",
    "TripStop",
    "User",
    "UserSession",
]
