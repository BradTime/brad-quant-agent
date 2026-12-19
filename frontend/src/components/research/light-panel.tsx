'use client';

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Scale } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Card } from '@/components/ui/card';
import { getApiErrorMessage } from '@/lib/api/errors';
import {
  researchApi,
  researchKeys,
  type LightFact,
  type LightPanel as LightPanelData,
  type LightRejection,
} from '@/lib/api/personal-research';
import { useAuthStore } from '@/stores/useAuthStore';
import { localTime, Notice, StockLink } from './facts';

const statusCopy: Record<LightPanelData['status'], string> = {
  ai_disabled: 'AI 未开启。这是本地规则评议，不是 AI 结论。',
  call_failed: '模型输出未采用。下面只保留本地事实，不是 AI 结论，不计入 AI 样本。',
  insufficient_input: '输入不足。没有用旧价格或零填充，也不是 AI 结论。',
  abstained: '本次弃权，不计入 AI 有效样本。',
  valid: '单模型注释已通过引用检查。这不是多方独立审查。',
};

const dispositionCopy = {
  veto: '风险否决',
  observe_only: '仅观察',
  research_candidate: '研究候选',
};

const ruleCopy: Record<string, string> = {
  data_conflict: '行情冲突',
  missing_close: '缺少收盘',
  suspended: '停牌',
  unlisted: '不在上市区间',
  risk_excluded: '确定性风险排除',
  short_window: '连续行情不足',
  no_intraday_range: '无日内价差',
  insufficient_screen: '五日筛选输入不足',
  evidence_mismatch: '引用了不存在的证据',
};

const skipCopy: Record<string, string> = {
  conflict: '行情冲突，不建立方向假设',
  missing: '缺少行情',
  suspended: '停牌',
  unlisted: '不在上市区间',
  short_window: '连续行情不足 5 日',
  no_intraday_range: '无日内价差',
  insufficient_screen: '不满足五日筛选输入',
};

const modelErrors: Record<string, string> = {
  unavailable: '模型调用失败，已保留本地事实。',
  budget_blocked: '已达到轻量评议的调用预算，未再请求模型。',
  ungrounded_number: '模型写出了证据中没有的数字，已丢弃。',
  compliance: '模型输出含确定性买卖表述，已丢弃。',
  uncited: '模型引用了不存在的证据，已丢弃。',
  forbidden_field: '模型输出含不允许的字段，已丢弃。',
  invalid_annotation: '模型输出无法解析，已丢弃。',
};

function citedFacts(ids: string[], facts: Map<string, LightFact>) {
  return ids.flatMap((id) => {
    const fact = facts.get(id);
    return fact ? [fact] : [];
  });
}

function FactLine({ fact }: { fact: LightFact }) {
  const value = typeof fact.value === 'number' ? fact.value.toLocaleString('zh-CN') : fact.value;
  return (
    <div className="break-words text-xs leading-5 text-muted-foreground">
      {fact.field} {value} {fact.unit} · {fact.source}
      {fact.tradeDate ? ` · ${fact.tradeDate}` : ''}
      {fact.reportDate ? ` · 报告期 ${fact.reportDate}` : ''}
      {' · 可见 '}{localTime(fact.visibleAt)}
      {fact.usable === false ? ' · 不可用' : ''}
      {fact.detail ? ` · ${fact.detail}` : ''}
    </div>
  );
}

function Rejection({ reason, facts }: { reason: LightRejection; facts: Map<string, LightFact> }) {
  return (
    <div className="space-y-1 py-2 text-sm">
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
        <StockLink code={reason.code} name={reason.code} />
        <span className="rounded-md bg-amber-500/10 px-2 py-0.5 text-xs">{ruleCopy[reason.rule] ?? reason.rule}</span>
        <span className="text-xs text-muted-foreground">{reason.detail}</span>
      </div>
      {citedFacts(reason.factIds, facts).map((fact) => <FactLine key={fact.id} fact={fact} />)}
    </div>
  );
}

export function LightPanelView({
  data, pending, error, onRecord,
}: {
  data: LightPanelData;
  pending: boolean;
  error: string | null;
  onRecord: () => void;
}) {
  const facts = new Map(data.facts.map((fact) => [fact.id, fact]));
  const headline = data.status === 'valid' && !data.aiConclusion
    ? '引用已核对，但风险规则否决了研究候选。不计入 AI 有效样本，不允许执行。'
    : !data.persisted && data.aiEnabled && data.status === 'ai_disabled'
      ? '这是固定前的本地预览，不是 AI 结论。模型只在固定时尝试一次。'
      : statusCopy[data.status];
  const empty = data.hypotheses.length === 0 && data.rejectionReasons.length === 0 && data.skipped.length === 0;
  return (
    <Card id="light-panel" className="min-w-0 space-y-3 p-4 lg:p-5">
      <div className="flex flex-wrap items-center gap-2">
        <h2 className="mr-auto inline-flex items-center gap-2 font-semibold">
          <Scale className="size-4 text-brand" />轻量评议
        </h2>
        <span className="rounded-md bg-brand-soft px-2 py-1 text-xs">{dispositionCopy[data.disposition]}</span>
        <Button size="sm" variant="outline" disabled={pending} onClick={onRecord}>固定本次评议</Button>
      </div>
      <p className="text-sm leading-6">{headline}</p>
      <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground">
        <span>行情目标日 <b className="font-medium text-foreground">{data.tradeDate}</b></span>
        <span>证据截止 {localTime(data.cutoff)}</span>
        <span>{data.persisted ? `已固定 ${localTime(data.recordedAt)}` : '当前是预览，尚未固定'}</span>
        {data.poolVersion && <span>核心池 {data.poolVersion.slice(0, 8)}</span>}
      </div>
      {data.executionApproved
        ? <Notice>输出异常：出现了执行许可。</Notice>
        : <p className="text-xs text-muted-foreground">{data.notice}</p>}
      <p className="text-xs text-muted-foreground">
        {data.independentReview
          ? '输出异常：把同一来源标成了多方独立审查。'
          : '不是多方独立审查。反证方先阅读证据，研究员的说法不会先给反证方。'}
        {!data.persisted && !data.aiEnabled && ' 打开页面不会调用模型。'}
      </p>
      {data.modelError && <Notice>{modelErrors[data.modelError] ?? '模型输出未采用。'}</Notice>}
      {error && <Notice>{error}</Notice>}
      {empty && <p className="rounded-md bg-muted/50 p-4 text-sm text-muted-foreground">暂无标的。请添加自选或查看模拟持仓。</p>}
      {data.hypotheses.map((item) => (
        <div key={item.code} className="space-y-1 border-t py-2 text-sm">
          <div className="flex flex-wrap items-baseline gap-x-3">
            <StockLink code={item.code} name={item.name} />
            <span className="text-xs text-muted-foreground">{item.direction === 'up' ? '上行观察假设' : '不建立上行假设'}</span>
          </div>
          <p className="text-xs leading-5 text-muted-foreground">{item.statement} {item.invalidation}</p>
          {citedFacts(item.supportCites, facts).map((fact) => <FactLine key={fact.id} fact={fact} />)}
        </div>
      ))}
      {data.skipped.length > 0 && (
        <div className="space-y-1 text-xs text-muted-foreground">
          {data.skipped.map((item) => (
            <p key={item.code}>{item.name || item.code}：{skipCopy[item.reason] ?? item.reason}</p>
          ))}
        </div>
      )}
      {data.rejectionReasons.length > 0 && (
        <div className="divide-y border-t">
          {data.rejectionReasons.map((reason) => (
            <Rejection key={`${reason.code}-${reason.rule}`} reason={reason} facts={facts} />
          ))}
        </div>
      )}
      <details className="text-xs text-muted-foreground">
        <summary className="cursor-pointer">查看完整记录</summary>
        <pre className="mt-2 whitespace-pre-wrap rounded-md bg-muted/50 p-3 leading-5">{data.summary}</pre>
      </details>
    </Card>
  );
}

export function LightPanel() {
  const userId = useAuthStore((state) => state.user?.id);
  const client = useQueryClient();
  const { data, isPaused, isError, refetch, isFetching } = useQuery({
    queryKey: researchKeys.panel(userId),
    queryFn: researchApi.panel,
    enabled: !!userId,
    retry: false,
  });
  const record = useMutation({
    mutationFn: researchApi.recordPanel,
    onSuccess: (next) => client.setQueryData(researchKeys.panel(userId), next),
  });
  if (!data?.enabled) {
    return isError || isPaused
      ? <Notice>轻量评议暂不可用。<button className="underline" onClick={() => refetch()}>重试</button></Notice>
      : null;
  }
  return (
    <LightPanelView
      data={data}
      pending={record.isPending || isFetching}
      error={record.isError ? getApiErrorMessage(record.error, '评议没有固定，请稍后重试。') : null}
      onRecord={() => record.mutate()}
    />
  );
}
