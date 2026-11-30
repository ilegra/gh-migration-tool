"""gh-migration-tool: Extensible Python SDK for SCM-to-GitHub migrations."""

from gh_migration_tool.contracts import (
    CheckResult,
    GitHubSetup,
    InventoryClient,
    InventoryUpdateResult,
    MigrationStageResult,
    MigrationUnit,
    Migrator,
    OriginLock,
    OriginLockResult,
    OriginSnapshot,
    PipelineMigrationResult,
    PipelineMigrator,
    PostCheck,
    PreCheck,
    SetupResult,
    TokenProvider,
    UnitExecutionRecord,
    UnitStatus,
    WaveContext,
    WaveLoader,
    WaveReport,
)
from gh_migration_tool.destinations.github import (
    GitHubActionsTriggerPostCheck,
    GitHubApiSetup,
    GitHubAppTokenProvider,
    VerifyRepoExistsGitHubSetup,
)
from gh_migration_tool.engine import (
    FileWaveLoader,
    GitSyncMigrator,
    ReportFormatter,
    SourceDriftPostCheck,
)
from gh_migration_tool.origins import (
    BitbucketCloudOriginLock,
    JenkinsJobPreCheck,
    JenkinsTriggerPostCheck,
)
from gh_migration_tool.runner import WaveRunner, run_pipeline_rollback_operation
from gh_migration_tool.settings import MigrationSettings

__version__ = "0.1.0"

__all__ = [
    "BitbucketCloudOriginLock",
    "CheckResult",
    "FileWaveLoader",
    "GitHubActionsTriggerPostCheck",
    "GitHubApiSetup",
    "GitHubAppTokenProvider",
    "GitHubSetup",
    "GitSyncMigrator",
    "InventoryClient",
    "InventoryUpdateResult",
    "JenkinsJobPreCheck",
    "JenkinsTriggerPostCheck",
    "MigrationSettings",
    "MigrationStageResult",
    "MigrationUnit",
    "Migrator",
    "OriginLock",
    "OriginLockResult",
    "OriginSnapshot",
    "PipelineMigrationResult",
    "PipelineMigrator",
    "PostCheck",
    "PreCheck",
    "ReportFormatter",
    "SetupResult",
    "SourceDriftPostCheck",
    "TokenProvider",
    "UnitExecutionRecord",
    "UnitStatus",
    "VerifyRepoExistsGitHubSetup",
    "WaveContext",
    "WaveLoader",
    "WaveReport",
    "WaveRunner",
    "__version__",
    "run_pipeline_rollback_operation",
]
