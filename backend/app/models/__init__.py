"""ORM models and schemas (include point-in-time fields for backtest correctness)."""

from app.models.admin import AdminPrivilegeAudit
from app.models.auth import AuthThrottle, EmailVerification, VerificationEmailOutbox
from app.models.backtest import BacktestRun
from app.models.brief import MorningBrief
from app.models.broker import (
    BrokerBinding,
    BrokerEvent,
    BrokerFilingProfile,
    BrokerOrder,
    BrokerRateWindow,
    BrokerReconciliation,
    BrokerRehearsalRun,
)
from app.models.chat import ChatMessage, ChatSession, UserMemory
from app.models.decision import DecisionEvent, DecisionRun
from app.models.document import Document
from app.models.evolution import (
    BehaviorAttribution,
    BehaviorAttributionAttempt,
    EvolutionObservation,
    EvolutionProgram,
    EvolutionSignalCommitment,
    EvolutionTransition,
)
from app.models.extra import (
    CapitalFlow,
    CapitalFlowVintage,
    DragonTiger,
    FinancialSummary,
    NewsItem,
    TushareDailyBasic,
    TushareMoneyflowDaily,
)
from app.models.ingestion import (
    DailyBasicHistorySnapshot,
    IndustryMembershipSnapshot,
    IngestionRun,
    MoneyflowHistorySnapshot,
    TushareBootstrapDailyManifest,
)
from app.models.job import BacktestJob
from app.models.market import (
    AdjustFactor,
    DailyBar,
    ForwardScreen,
    Instrument,
    InstrumentIndustryMembershipHistory,
    InstrumentIndustryVintage,
    InstrumentStatusHistory,
    InstrumentSuspensionDaily,
    MinuteBar,
)
from app.models.prediction import (
    PortfolioAllocationDecision,
    PortfolioRiskProfile,
    PredictionForecast,
    PredictionModelRun,
    PredictionPromotionAudit,
    RegimeSnapshot,
)
from app.models.prediction_ops import PredictionOpsJob
from app.models.research import (
    LightPanelReview,
    PersonalObservation,
    ResearchPoolDay,
    ResearchReport,
)
from app.models.room import (
    DecisionNotification,
    DecisionOverride,
    DecisionRoomAudit,
    DecisionRoomControl,
    StepUpGrant,
    StepUpThrottle,
    TotpRecoveryCode,
    UserArtifactDeletion,
    UserTotpFactor,
)
from app.models.strategy import Strategy, StrategyVersion
from app.models.trading import SimAccount, SimOrder, SimPosition, SimTrade
from app.models.training import (
    AIGenerationTrace,
    AITrainingFeedback,
    TrainingCandidate,
    TrainingConsent,
    TrainingDataset,
    TrainingDatasetItem,
)
from app.models.universe import UniverseMembershipDaily, UniverseSnapshotDaily
from app.models.user import User
from app.models.watchlist import WatchlistItem

__all__ = [
    "User",
    "AdminPrivilegeAudit",
    "AuthThrottle",
    "EmailVerification",
    "VerificationEmailOutbox",
    "Instrument",
    "InstrumentIndustryMembershipHistory",
    "InstrumentIndustryVintage",
    "InstrumentSuspensionDaily",
    "InstrumentStatusHistory",
    "DailyBar",
    "MinuteBar",
    "AdjustFactor",
    "CapitalFlow",
    "CapitalFlowVintage",
    "FinancialSummary",
    "TushareMoneyflowDaily",
    "TushareDailyBasic",
    "DragonTiger",
    "NewsItem",
    "IngestionRun",
    "IndustryMembershipSnapshot",
    "DailyBasicHistorySnapshot",
    "MoneyflowHistorySnapshot",
    "TushareBootstrapDailyManifest",
    "WatchlistItem",
    "MorningBrief",
    "BrokerBinding",
    "BrokerEvent",
    "BrokerFilingProfile",
    "BrokerOrder",
    "BrokerReconciliation",
    "BrokerRehearsalRun",
    "BrokerRateWindow",
    "ChatSession",
    "ChatMessage",
    "UserMemory",
    "DecisionEvent",
    "DecisionRun",
    "Document",
    "BehaviorAttribution",
    "BehaviorAttributionAttempt",
    "EvolutionObservation",
    "EvolutionProgram",
    "EvolutionSignalCommitment",
    "EvolutionTransition",
    "ForwardScreen",
    "LightPanelReview",
    "PersonalObservation",
    "ResearchPoolDay",
    "ResearchReport",
    "DecisionNotification",
    "DecisionOverride",
    "DecisionRoomAudit",
    "DecisionRoomControl",
    "StepUpGrant",
    "StepUpThrottle",
    "TotpRecoveryCode",
    "UserTotpFactor",
    "UserArtifactDeletion",
    "PredictionModelRun",
    "PredictionForecast",
    "PredictionPromotionAudit",
    "PredictionOpsJob",
    "PortfolioRiskProfile",
    "RegimeSnapshot",
    "PortfolioAllocationDecision",
    "BacktestRun",
    "BacktestJob",
    "Strategy",
    "StrategyVersion",
    "SimAccount",
    "SimOrder",
    "SimPosition",
    "SimTrade",
    "TrainingConsent",
    "AIGenerationTrace",
    "AITrainingFeedback",
    "TrainingCandidate",
    "TrainingDataset",
    "TrainingDatasetItem",
    "UniverseMembershipDaily",
    "UniverseSnapshotDaily",
]
