import { apiClient } from './client';

export type Pool = 'core' | 'research' | 'expanded' | 'market';
type LightResult<T> = { enabled: false } | ({ enabled: true } & T);

export interface CloseEvidence {
  tradeDate: string;
  source: string;
  fetchedAt: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  amount: number;
}

export interface ResearchMember {
  code: string;
  name: string;
  holding: boolean;
  watchlist: boolean;
  quantity: number;
  status: 'valid' | 'missing' | 'suspended' | 'conflict' | 'unlisted';
  reason: string | null;
  risks: string[];
  available: number;
  consecutive: number;
  latest: CloseEvidence | null;
  changePercent: number | null;
}

export interface ResearchTimes {
  tradeDate: string;
  generatedAt: string;
  lastSyncedAt: string | null;
  marketState: 'holiday' | 'before_close' | 'after_close';
}

type SyncState = 'running' | 'partial' | 'succeeded' | 'failed' | 'interrupted' | 'not_run';

export interface PoolQuality extends ResearchTimes {
  pool: Pool;
  status: 'disabled' | 'preview' | 'frozen' | 'invalid' | 'not_run';
  schedulerEnabled: boolean;
  message: string | null;
  source: string | null;
  exchanges: string[];
  version: string | null;
  frozenAt: string | null;
  sync: {
    status: SyncState;
    attempt: number;
    completed?: number;
    requested?: number;
    inserted?: number;
    previousFailures?: number;
    failedCodes?: string[];
    finishedAt?: string;
    details?: Record<string, { issues: string[]; attempts: Record<string, string> }>;
  };
  summary: {
    total: number;
    valid: number;
    consecutive5: number;
    complete: number;
    window: number;
    suspended: number;
    missing: number;
    conflicts: number;
    unlisted: number;
    shortListing: number;
    missingCodes: string[];
    conflictCodes: string[];
    sources: Record<string, number>;
  };
  items: ResearchMember[];
}

export interface PersonalBrief extends ResearchTimes {
  syncStatus: SyncState;
  delivery: {
    scheduledFor: string;
    status: 'ready' | 'disabled' | 'scheduled' | 'not_run' | 'holiday';
    id?: string;
    generatedAt?: string;
  };
  items: (ResearchMember & {
    netShares: number | null;
    news?: { title: string; source: string; publishedAt: string; fetchedAt: string };
    financial?: { reportDate: string; roe: number | null; source: string; availableAt: string };
    flow?: { tradeDate: string; mainNet: number | null; source: string; availableAt: string };
  })[];
}

export interface Observation {
  signalDate: string;
  targetDate: string;
  recordedAt: string;
  version: string;
  rule: string;
  status: 'waiting' | 'pending' | 'partial' | 'verified' | 'expired' | 'no_candidates';
  verified: number;
  positive: number;
  covered: number;
  total: number;
  picks: {
    code: string;
    name: string;
    momentum: number;
    relativeAmount: number;
    maxRange: number;
    bars: CloseEvidence[];
    result: {
      status: string;
      reason: string | null;
      firstIssue?: string | null;
      return?: number | null;
      bar?: CloseEvidence | null;
    };
  }[];
}

export interface PersonalReview {
  window: 'before_close' | 'holiday' | 'open' | 'missed_window';
  schedulerEnabled: boolean;
  recorded: boolean;
  deadline: string;
  tradeDate: string;
  history: Observation[];
  syncStatus: SyncState;
  lastAttempt: { checkedAt: string; status: 'created' | 'insufficient_data' | 'no_candidates' } | null;
  action?: string;
}

export interface LightFact {
  id: string;
  code: string;
  field: string;
  unit: string;
  value: string | number;
  source: string;
  tradeDate: string | null;
  reportDate: string | null;
  visibleAt: string;
  usable: boolean;
  detail: string | null;
}

export interface LightHypothesis {
  code: string;
  name: string;
  direction: 'up' | 'not_up';
  statement: string;
  supportCites: string[];
  riskCites: string[];
  invalidation: string;
}

export interface LightRejection {
  code: string;
  rule: string;
  detail: string;
  factIds: string[];
}

export type LightStatus = 'ai_disabled' | 'call_failed' | 'insufficient_input' | 'abstained' | 'valid';

export interface LightPanel {
  persisted: boolean;
  id: string | null;
  recordedAt: string | null;
  aiEnabled: boolean;
  tradeDate: string;
  cutoff: string;
  poolVersion: string | null;
  status: LightStatus;
  disposition: 'veto' | 'observe_only' | 'research_candidate';
  executionApproved: boolean;
  countsAsAiSample: boolean;
  aiConclusion: boolean;
  independentReview: boolean;
  reviewMethod: string;
  experimentalMethod: string | null;
  modelError: string | null;
  summary: string;
  hypotheses: LightHypothesis[];
  skipped: { code: string; name: string; reason: string; cites: string[] }[];
  rejectionReasons: LightRejection[];
  candidates: string[];
  facts: LightFact[];
  notice: string;
}

export const researchKeys = {
  all: (userId?: string) => ['personal-research', userId] as const,
  quality: (userId: string | undefined, pool: Pool) => [...researchKeys.all(userId), 'quality', pool] as const,
  brief: (userId?: string) => [...researchKeys.all(userId), 'brief'] as const,
  review: (userId?: string) => [...researchKeys.all(userId), 'review'] as const,
  panel: (userId?: string) => [...researchKeys.all(userId), 'panel'] as const,
};

// The user ID scopes only the query cache. The server obtains identity from the session.
export const researchApi = {
  quality: async (pool: Pool) =>
    (await apiClient.get<LightResult<PoolQuality>>('/market/data-quality', { params: { pool } })).data,
  refreshCore: async () =>
    (await apiClient.post<{ started: boolean }>('/market/data-quality/refresh')).data,
  brief: async () => (await apiClient.get<LightResult<PersonalBrief>>('/brief/personal')).data,
  review: async () => (await apiClient.get<LightResult<PersonalReview>>('/market/personal-review')).data,
  verify: async (record: boolean) =>
    (await apiClient.post<LightResult<PersonalReview>>('/market/personal-review', null, { params: { record } })).data,
  panel: async () => (await apiClient.get<LightResult<LightPanel>>('/market/light-panel')).data,
  recordPanel: async () => (await apiClient.post<LightResult<LightPanel>>('/market/light-panel')).data,
};
