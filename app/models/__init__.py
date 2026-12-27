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
from app.models.builder import (
    BuilderAiCall,
    BuilderPluginProposal,
    BuilderRequirement,
    BuilderRequirementMapping,
    BuilderWorkflowProposal,
    BuilderWriteRequest,
)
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
from app.models.learning import (
    LearningAiInvocation,
    LearningCard,
    LearningCourse,
    LearningCourseJob,
    LearningCourseLesson,
    LearningEvidence,
    LearningPath,
    LearningPreferences,
)
from app.models.model_calls import ModelCall
from app.models.music import (
    MusicApiKey,
    MusicClient,
    MusicRenderJob,
    MusicTrack,
    MusicTrackUsage,
)
from app.models.orch import (
    OrchEvent,
    OrchSideEffect,
    OrchStep,
    OrchTask,
    OrchWorkflow,
    OrchWorkflowVersion,
)
from app.models.places import Place, SuggestionRun, Trip, TripStop
from app.models.plugins import Plugin, PluginArtifact, PluginExecution, PluginVersion
from app.models.profile import Profile, ProfileImage
from app.models.repairs import Incident, RepairTask
from app.models.reviews import Review
from app.models.runtime import OrchControlRequest
from app.models.studio import (
    StudioApproval,
    StudioAsset,
    StudioBrand,
    StudioBrandGrant,
    StudioJob,
    StudioProject,
    StudioRevision,
    StudioSocialAccount,
)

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
    "BuilderAiCall",
    "BuilderPluginProposal",
    "BuilderRequirement",
    "BuilderRequirementMapping",
    "BuilderWorkflowProposal",
    "BuilderWriteRequest",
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
    "LearningAiInvocation",
    "LearningCard",
    "LearningCourse",
    "LearningCourseJob",
    "LearningCourseLesson",
    "LearningEvidence",
    "LearningPath",
    "LearningPreferences",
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
    "OrchControlRequest",
    "OrchEvent",
    "OrchSideEffect",
    "OrchStep",
    "OrchTask",
    "OrchWorkflow",
    "OrchWorkflowVersion",
    "Place",
    "Plugin",
    "PluginArtifact",
    "PluginExecution",
    "PluginVersion",
    "Profile",
    "ProfileImage",
    "RepairTask",
    "RepoEvent",
    "Review",
    "Role",
    "ScheduledJob",
    "Service",
    "ServiceSnapshot",
    "StudioApproval",
    "StudioAsset",
    "StudioBrand",
    "StudioBrandGrant",
    "StudioJob",
    "StudioProject",
    "StudioRevision",
    "StudioSocialAccount",
    "SuggestionRun",
    "Trip",
    "TripStop",
    "User",
    "UserSession",
]
