'use client';

import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { CalendarCheck2, ChevronDown } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Card } from '@/components/ui/card';
import { getApiErrorMessage } from '@/lib/api/errors';
import { researchApi, researchKeys, type Observation, type PersonalReview } from '@/lib/api/personal-research';
import { useAuthStore } from '@/stores/useAuthStore';
import { Change, localTime, Notice, StockLink } from './facts';

const resultLabels = {
  waiting: '等待验证日', pending: '待核实', partial: '部分已验证',
  verified: '已验证', expired: '核验期结束', no_candidates: '有效分析后无候选',
};
const actionLabels: Record<string, string> = {
  empty: '暂无标的，请先添加自选或查看模拟持仓。',
  insufficient_data: '没有标的具备连续 5 日有效行情。补齐后可在截止前重试。',
  missed_window: '已过记录截止时间，不能补写判断。',
  calendar_unavailable: '尚无下一交易日的日历证据，本次未记录。',
  created: '已固定本次名单和行情依据。',
  no_candidates: '分析已完成，没有符合条件的标的。',
  recorded: '今天的观察已固定。',
  checked: '已核验到期记录。缺失或迟到的行情仍待核实。',
};

export function ReviewRecord({ row }: { row: Observation }) {
  return (
    <div className="space-y-2 rounded-lg border p-3">
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-sm">
        <span className="text-muted-foreground">观察 <b className="font-medium text-foreground">{row.signalDate}</b></span>
        <span className="text-muted-foreground">验证 <b className="font-medium text-foreground">{row.targetDate}</b></span>
        <span className="rounded-md bg-brand-soft px-2 py-1 text-xs">{resultLabels[row.status]}</span>
        {row.picks.length > 0 && (
          <span className="text-xs text-muted-foreground">
            已验证 {row.verified}/{row.picks.length} 只
            {row.verified > 0 && ` · 正收益 ${row.positive}/${row.verified}`}
          </span>
        )}
      </div>
      <div className="text-xs text-muted-foreground">
        记录于 {localTime(row.recordedAt)} · 核心池 {row.version.slice(0, 8)} · 五日数据齐备 {row.covered}/{row.total}
      </div>
      <div className="divide-y">
        {row.picks.map((item) => {
          const result = item.result;
          return (
            <div key={item.code} className="flex flex-wrap items-baseline gap-x-5 gap-y-1 py-2 text-sm">
              <StockLink name={item.name} code={item.code} />
              <span className="text-xs text-muted-foreground">
                五日变化 <Change percent={item.momentum * 100} /> · 量额比 {item.relativeAmount.toFixed(2)} 倍
              </span>
              <div className="ml-auto text-xs">
                {result.return != null ? <Change percent={result.return * 100} /> : result.reason}
              </div>
              <details className="group w-full text-xs">
                <summary className="inline-flex cursor-pointer items-center gap-1 text-muted-foreground">
                  查看当时依据 <ChevronDown className="size-3 group-open:rotate-180" />
                </summary>
                <div className="mt-2 space-y-1 rounded-md bg-muted/50 p-3 leading-5">
                  <p>规则 {row.rule} · 最大日内振幅 {(item.maxRange * 100).toFixed(2)}%</p>
                  {item.bars.map((bar) => (
                    <div key={bar.tradeDate} className="break-words">
                      {bar.tradeDate} · 收 {bar.close.toFixed(2)} 元 · 高/低 {bar.high.toFixed(2)}/{bar.low.toFixed(2)} 元
                      {' · 成交额 '}{bar.amount.toLocaleString('zh-CN')} 元 · {bar.source} · {localTime(bar.fetchedAt)}
                    </div>
                  ))}
                  {result.bar && <p className="border-t pt-1">
                    验证日 {result.bar.tradeDate} · 开 {result.bar.open.toFixed(2)} / 收 {result.bar.close.toFixed(2)} 元
                    {' · '}{result.bar.source} · 同步 {localTime(result.bar.fetchedAt)}
                  </p>}
                  {result.firstIssue && <p>首次未决原因：{result.firstIssue}</p>}
                </div>
              </details>
            </div>
          );
        })}
      </div>
    </div>
  );
}

function ReviewHistory({ data }: { data: PersonalReview }) {
  const [selected, setSelected] = useState('');
  const latest = data.history[0];
  const due = data.history.find(r => r.targetDate <= data.tradeDate);
  const row = data.history.find(r => r.signalDate === selected) ?? due ?? latest;
  if (!row) {
    return <p className="rounded-md bg-muted/50 p-4 text-sm text-muted-foreground">
      暂无个人观察。仅核验收盘后事先记录的名单，不根据历史行情补造判断。
    </p>;
  }
  return (
    <>
      <div className="flex flex-wrap items-center gap-3 text-sm">
        <label className="flex items-center gap-2 text-xs text-muted-foreground">
          观察记录
          <select className="rounded-md border bg-background px-2 py-1.5 text-foreground"
            value={row.signalDate} onChange={(e) => setSelected(e.target.value)}>
            {data.history.map(r => (
              <option key={r.signalDate} value={r.signalDate}>{r.signalDate} · {resultLabels[r.status]}</option>
            ))}
          </select>
        </label>
        {row !== latest && (
          <button type="button" onClick={() => setSelected(latest.signalDate)} className="text-xs hover:underline">
            最新关注 · {latest.signalDate}：{latest.picks.map(p => p.name || p.code).join('、') || '无候选'} →
          </button>
        )}
      </div>
      <ReviewRecord row={row} />
    </>
  );
}

export function PersonalReviewPanel() {
  const userId = useAuthStore(s => s.user?.id);
  const client = useQueryClient();
  const { data, isPaused, isError, refetch } = useQuery({
    queryKey: researchKeys.review(userId), queryFn: researchApi.review,
    enabled: !!userId, retry: false, refetchInterval: 300000,
  });
  const verify = useMutation({
    mutationFn: researchApi.verify,
    onSuccess: (next) => {
      client.setQueryData(researchKeys.review(userId), next);
      void client.invalidateQueries({ queryKey: researchKeys.quality(userId, 'core') });
    },
  });
  if (!data?.enabled) {
    return isError || isPaused
      ? <Notice>个人复盘暂不可用。<button className="underline" onClick={() => refetch()}>重试</button></Notice>
      : null;
  }
  const canRecord = !data.recorded && data.window === 'open';
  const status = {
    holiday: '休市，只核验已有记录',
    before_close: '尚未收盘，只核验已有记录',
    missed_window: data.recorded ? '今天已记录' : '已错过记录窗口，不补写',
    open: data.recorded ? '今天已记录' : `今日 ${data.deadline} 前可记录`,
  }[data.window];
  const noRun = !data.lastAttempt && data.schedulerEnabled && data.syncStatus === 'not_run';
  return (
    <Card id="personal-review" className="min-w-0 space-y-3 p-4 lg:p-5">
      <div className="flex flex-wrap items-center gap-2">
        <h2 className="mr-auto inline-flex items-center gap-2 font-semibold">
          <CalendarCheck2 className="size-4 text-brand" />个人复盘
        </h2>
        <span className="text-xs text-muted-foreground">{status} · {data.schedulerEnabled ? '21:15 / 23:15 自动核验' : '调度未开启'}</span>
        <Button variant="outline" size="sm" disabled={verify.isPending || isPaused} onClick={() => verify.mutate(false)}>核验到期观察</Button>
        {canRecord && <Button size="sm" disabled={verify.isPending || isPaused} onClick={() => verify.mutate(true)}>记录今日观察</Button>}
      </div>
      {(isPaused || isError) && <Notice>当前无法更新，仅展示上次读取的复盘记录。</Notice>}
      {verify.isError && <Notice>{getApiErrorMessage(verify.error, '核验失败，请稍后重试。')}</Notice>}
      {data.syncStatus === 'failed' && <Notice>核心池同步失败。本次仅核验已有数据，不以旧行情替代。</Notice>}
      {data.lastAttempt?.status === 'insufficient_data' && (
        <Notice>{localTime(data.lastAttempt.checkedAt)} 核对时，没有标的具备连续 5 日有效行情。未写入本期观察。</Notice>
      )}
      {noRun && <p className="text-xs text-muted-foreground">
        {data.tradeDate} 尚无运行记录。自动任务需要应用和调度进程在计划时间运行。
      </p>}
      {data.action && <p role="status" className="text-xs">{actionLabels[data.action]}</p>}
      <ReviewHistory data={data} />
      <p className="text-xs leading-5 text-muted-foreground">
        核心池内取连续 5 日涨幅为正的标的，按涨幅、相对成交额和振幅排序，最多 5 只。
        仅观察下一交易日开盘至收盘的价格变化，不含费用与滑点，不代表可成交收益，不计入模型晋级。
      </p>
    </Card>
  );
}
