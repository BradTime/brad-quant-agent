import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import {
  researchKeys,
  type LightPanel,
  type Observation,
  type PersonalBrief,
  type PoolQuality,
  type ResearchMember,
} from '@/lib/api/personal-research';
import { LightPanelView } from './light-panel';
import { QualityDetails } from './pool-quality';
import { PersonalBriefView } from './personal-brief';
import { ReviewRecord } from './personal-review';

const times = {
  tradeDate: '2026-12-11',
  generatedAt: '2026-12-14T00:30:00Z',
  lastSyncedAt: '2026-12-11T09:01:00Z',
  marketState: 'before_close' as const,
};

const bar = {
  tradeDate: '2026-12-10', source: 'baostock', fetchedAt: '2026-12-10T09:00:00Z',
  open: 10, close: 11, high: 12, low: 9, volume: 1000, amount: 11000,
};

const member: ResearchMember = {
  code: '600000.SH', name: '示例甲', holding: true, quantity: 100, watchlist: true,
  status: 'suspended', reason: '确认停牌', risks: [], available: 119, consecutive: 0,
  latest: bar, changePercent: null,
};

const panel: PoolQuality = {
  ...times, pool: 'core', status: 'frozen', exchanges: ['SH'], version: 'abcd1234',
  frozenAt: times.lastSyncedAt, source: 'personal', schedulerEnabled: true, message: null,
  summary: {
    total: 2, valid: 1, consecutive5: 1, complete: 0, window: 120, suspended: 1,
    conflicts: 0, missing: 0, shortListing: 0, unlisted: 0, missingCodes: [], conflictCodes: [],
    sources: { baostock: 1 },
  },
  sync: { status: 'partial', attempt: 2, completed: 2, requested: 2, inserted: 1, failedCodes: [member.code] },
  items: [member, { ...member, code: '600036.SH', name: '示例乙', holding: false, quantity: 0,
    status: 'valid', latest: { ...bar, tradeDate: times.tradeDate }, reason: null, consecutive: 5 }],
};

describe('轻量个人工作台', () => {
  it('isolates each user and pool cache', () => {
    expect(researchKeys.quality('u1', 'core')).not.toEqual(researchKeys.quality('u2', 'core'));
    expect(researchKeys.quality('u1', 'core')).not.toEqual(researchKeys.quality('u1', 'research'));
    expect(researchKeys.review('u1')).not.toEqual(researchKeys.review('u2'));
    expect(researchKeys.panel('u1')).not.toEqual(researchKeys.panel('u2'));
    expect(researchKeys.brief('u1')).not.toEqual(researchKeys.brief('u2'));
  });

  it('keeps the denominator, stale labels and distinct Shanghai timestamps', () => {
    const html = renderToStaticMarkup(<QualityDetails data={panel} />);
    for (const text of ['50.0%', '旧价', '2026-12-10', '2026-12-11', '08:30', '17:01',
      '确认停牌', '部分未补齐', '第 2 次', '120 日', 'baostock']) {
      expect(html).toContain(text);
    }
  });

  it('does not present missing or disabled pools as zero performance', () => {
    const empty = renderToStaticMarkup(
      <QualityDetails data={{ ...panel, summary: { ...panel.summary, total: 0 }, items: [] }} />
    );
    expect(empty).toContain('暂无标的');
    expect(empty).not.toContain('%');
    const disabled = renderToStaticMarkup(<QualityDetails data={{ ...panel, pool: 'market', status: 'disabled' }} />);
    expect(disabled).toContain('未开启市场级同步');
    expect(disabled).not.toContain('600000.SH');
  });

  it('separates personal holdings from other watch items with a single evidence path', () => {
    const data: PersonalBrief = {
      ...times, syncStatus: 'not_run', delivery: { status: 'not_run', scheduledFor: '08:30' },
      items: panel.items.map(item => ({ ...item, netShares: null })),
    };
    const html = renderToStaticMarkup(
      <PersonalBriefView data={data} refreshing={false} onRefresh={() => {}} onArchive={() => {}} />
    );
    expect(html.indexOf('模拟持仓与风险')).toBeLessThan(html.indexOf('其他自选动态'));
    expect(html.match(/示例甲/g)).toHaveLength(1);
    expect(html).toContain('未调用 AI');
    expect(html).toContain('未见归档');
    expect(html).toContain('/market/600000.SH');
    expect(html).toContain('暂无可核实 ROE');
  });

  it('shows the original dates and partial results, without valuing a missing observation at zero', () => {
    const pick = { code: member.code, name: member.name, momentum: 0.01, relativeAmount: 2, maxRange: 0.1, bars: [bar] };
    const row: Observation = {
      signalDate: times.tradeDate, targetDate: '2026-12-14', recordedAt: times.lastSyncedAt,
      rule: 'test', version: 'abcdef12', verified: 1, positive: 1, covered: 2, total: 2,
      status: 'partial', picks: [
        { ...pick, result: { status: 'verified', return: 0.015, reason: null } },
        { ...pick, code: '000001.SZ', result: { status: 'late', reason: '行情迟到，需核实' } },
      ],
    };
    const html = renderToStaticMarkup(<ReviewRecord row={row} />);
    expect(html).toContain('2026-12-11');
    expect(html).toContain('2026-12-14');
    expect(html).toContain('已验证 1/2');
    expect(html).toContain('正收益 1/1');
    expect(html).toContain('+1.50%');
    expect(html).toContain('行情迟到');
    expect(html).not.toContain('+0.00%');
  });

  it('labels a veto and a failed model call as local facts, not an AI conclusion', () => {
    const fact = {
      id: '600000.SH:risk:ST', code: '600000.SH', field: 'risk', unit: 'text', value: 'ST 风险警示',
      source: 'instrument_status_history', tradeDate: '2026-12-11', reportDate: null,
      visibleAt: '2026-12-11T09:00:00Z', usable: true, detail: 'ST 风险警示',
    };
    const base: LightPanel = {
      persisted: false, id: null, recordedAt: null, aiEnabled: false, tradeDate: '2026-12-11',
      cutoff: '2026-12-11T13:15:00Z', poolVersion: 'abcdef1234567890', status: 'ai_disabled',
      disposition: 'veto', executionApproved: false, countsAsAiSample: false, aiConclusion: false,
      independentReview: false, reviewMethod: 'deterministic_roles', experimentalMethod: null,
      modelError: null, summary: 'AI 未开启，这是本地事实摘要，不是 AI 结论',
      hypotheses: [{
        code: fact.code, name: '示例甲', direction: 'up', supportCites: [], riskCites: [fact.id],
        statement: '下一交易日开盘至收盘的价格观察假设为上行。', invalidation: '目标日停牌则不结算。',
      }],
      skipped: [],
      rejectionReasons: [{ code: fact.code, rule: 'risk_excluded', detail: '确定性风险规则优先于价格假设，已采纳', factIds: [fact.id] }],
      candidates: [], facts: [fact], notice: '仅形成研究记录，不创建订单，不允许执行',
    };
    const vetoed = renderToStaticMarkup(<LightPanelView data={base} pending={false} error={null} onRecord={() => {}} />);
    expect(vetoed).toContain('不是 AI 结论');
    expect(vetoed).toContain('风险否决');
    expect(vetoed).toContain('确定性风险排除');
    expect(vetoed).toContain('instrument_status_history');
    expect(vetoed).toContain('不创建订单');
    expect(vetoed).toContain('不是多方独立审查');
    expect(vetoed).not.toContain('建议买入');

    const failed = renderToStaticMarkup(
      <LightPanelView data={{ ...base, status: 'call_failed', modelError: 'unavailable', disposition: 'research_candidate' }}
        pending={false} error={null} onRecord={() => {}} />
    );
    expect(failed).toContain('不计入 AI 样本');
    expect(failed).toContain('模型调用失败');

    const missing = renderToStaticMarkup(
      <LightPanelView data={{ ...base, status: 'insufficient_input', hypotheses: [], rejectionReasons: [], facts: [] }}
        pending={false} error={null} onRecord={() => {}} />
    );
    expect(missing).toContain('没有用旧价格');
    expect(missing).toContain('暂无标的');
  });
});
