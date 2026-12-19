'use client';

import Link from 'next/link';
import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Database, Newspaper, RefreshCw } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Card } from '@/components/ui/card';
import { getApiErrorMessage } from '@/lib/api/errors';
import { researchApi, researchKeys, type Pool, type PoolQuality } from '@/lib/api/personal-research';
import { cn } from '@/lib/utils';
import { useAuthStore } from '@/stores/useAuthStore';
import { CloseFact, EmptyCore, localTime, MemberLabel, Notice, ResearchStamp } from './facts';

const pools: { id: Pool; name: string; hint: string }[] = [
  { id: 'core', name: '核心池', hint: '本人持仓与自选去重' },
  { id: 'research', name: '研究池', hint: '尚未预先配置 50–100 只研究标的' },
  { id: 'expanded', name: '扩展池', hint: '研究池稳定后，可按需配置 300–500 只标的' },
  { id: 'market', name: '全市场', hint: '未开启市场级同步，不影响个人早报与复盘' },
];

const exchanges: Record<string, string> = { SH: '沪', SZ: '深', BJ: '北' };
const statuses = {
  not_run: '未执行', running: '同步中', succeeded: '补采完成', partial: '部分未补齐',
  failed: '补采失败', interrupted: '同步中断',
};

function Coverage({ label, count, total }: { label: string; count: number; total: number }) {
  const rate = (count / total) * 100;
  return (
    <div className="min-w-0 space-y-1.5">
      <div className="text-xs text-muted-foreground">{label}</div>
      <div className="flex flex-wrap items-baseline justify-between gap-x-2">
        <span className="tnum text-lg font-semibold">{count}<span className="text-xs font-normal text-muted-foreground"> / {total}</span></span>
        <span className="tnum text-xs text-muted-foreground">{rate.toFixed(1)}%</span>
      </div>
      <div className="h-1 rounded-full bg-muted">
        <div className="h-full rounded-full bg-brand" style={{ width: `${rate}%` }} />
      </div>
    </div>
  );
}

export function QualityDetails({ data }: { data: PoolQuality }) {
  const { summary: s, sync, items } = data;
  const core = data.pool === 'core';
  const sources = Object.entries(s.sources).map(([key, n]) => `${key} ${n}`).join(' · ');
  const codes = ['SH', 'SZ', 'BJ'].filter(id => data.exchanges.includes(id)).map(id => exchanges[id]).join('');
  if (data.status === 'disabled') {
    return <p className="py-4 text-sm text-muted-foreground">{pools.find(p => p.id === data.pool)?.hint}。</p>;
  }
  if (data.status === 'invalid') return <Notice>{data.message}</Notice>;
  if (data.status === 'not_run') return <Notice>目标日尚无可核实的市场清单。个人数据可独立查看和补采。</Notice>;
  if (!s.total) return <EmptyCore />;
  return (
    <>
      <ResearchStamp data={data} />
      <div className="grid gap-x-6 gap-y-3 sm:grid-cols-2 lg:grid-cols-3">
        <Coverage label="当日有效" count={s.valid} total={s.total} />
        <Coverage label="连续 5 日 · 短期观察" count={s.consecutive5} total={s.total} />
        {core ? (
          <Coverage label={`连续 ${s.window} 日 · 长周期`} count={s.complete} total={s.total} />
        ) : (
          <div className="text-xs leading-6 text-muted-foreground">
            <div>清单来源 · {data.source === 'configured' ? '预先配置' : data.source}</div>
            <div>清单范围 · {codes || '待核实'}</div>
          </div>
        )}
      </div>
      <div className="flex flex-wrap gap-x-4 gap-y-1.5 text-xs">
        <span>确认停牌 {s.suspended}</span>
        <span>数据缺失 {s.missing}</span>
        <span>证据冲突 {s.conflicts}</span>
        <span>上市不足 {s.shortListing}</span>
        {s.unlisted > 0 && <span>上市区间外 {s.unlisted}</span>}
        <span className="text-muted-foreground">{sources ? `有效来源：${sources}` : '暂无有效来源'}</span>
      </div>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 rounded-lg bg-muted/60 px-3 py-2.5 text-xs" aria-live="polite">
        <span className="font-medium">{statuses[sync.status]}</span>
        {sync.attempt > 0 && (
          <>
            <span>第 {sync.attempt} 次 · 已核对 {sync.completed}/{sync.requested} · 新增 {sync.inserted} 条</span>
            <span>未补齐 {sync.failedCodes?.length ?? 0} 只{sync.previousFailures ? `（上次 ${sync.previousFailures} 只）` : ''}</span>
            {sync.finishedAt && <span>{localTime(sync.finishedAt)}</span>}
          </>
        )}
        <span className="ml-auto text-muted-foreground" title={data.version ?? ''}>
          {data.frozenAt ? `已固定 ${localTime(data.frozenAt)}` : '当前成员预览'} · {data.version?.slice(0, 8)}
        </span>
      </div>
      {core && <p className="text-xs text-muted-foreground">
        {data.frozenAt ? '本期成员已固定。持仓及自选变动可在个人早报查看，下一期重新取样。' : '首次补采或记录观察时固定本期成员。'}
        {!data.schedulerEnabled && ' 自动调度未开启。'}
      </p>}
      {data.source === 'local' && <Notice>仅有本地清单，无法核实当日市场范围，公共筛选暂停。</Notice>}
      {['partial', 'failed', 'interrupted'].includes(sync.status) && (
        <Notice>
          当前未能更新全部数据。旧价仅供核对。
          {core && '可手动重试，自动补采只处理缺口。'}
          {data.schedulerEnabled ? '交易日 16:30、20:30 同步。' : '自动调度未开启。'}
        </Notice>
      )}
      {core ? (
        <div className="max-h-72 overflow-y-auto" tabIndex={0} aria-label="核心池明细">
          <table className="w-full text-left text-sm">
            <thead className="sticky top-0 bg-card text-xs text-muted-foreground">
              <tr>
                <th className="py-2 pr-3 font-medium">标的 / 身份</th>
                <th className="pr-3 font-medium">最近收盘 / 来源</th>
                <th className="pr-3 font-medium">有效 / 连续</th>
                <th className="font-medium">风险与补采记录</th>
              </tr>
            </thead>
            <tbody className="divide-y">
              {items.map((item) => {
                const info = sync.details?.[item.code];
                const issues = [item.reason, ...item.risks, ...(info?.issues ?? [])].filter(Boolean);
                return (
                  <tr key={item.code}>
                    <td className="min-w-36 py-3 pr-3"><MemberLabel item={item} /></td>
                    <td className="min-w-44 pr-3"><CloseFact item={item} /></td>
                    <td className="min-w-28 pr-3 text-xs">
                      {item.available} / {item.consecutive} 日
                      <div className="mt-1 text-muted-foreground">{item.consecutive >= 5 ? '五日数据齐备' : '不足 5 日'}</div>
                    </td>
                    <td className="min-w-36 py-2 text-xs leading-5">
                      <div>{issues.join('；') || '—'}</div>
                      {info && <div className="text-muted-foreground">
                        {Object.entries(info.attempts).map(([src, note]) => `${src}：${note}`).join(' · ')}
                      </div>}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      ) : (
        (s.missing + s.conflicts > 0) && <details className="text-xs">
          <summary className="cursor-pointer">查看缺失与冲突代码</summary>
          <div className="mt-2 max-h-32 overflow-auto leading-5 text-muted-foreground">
            缺失：{s.missingCodes.join('、') || '无'}<br />冲突：{s.conflictCodes.join('、') || '无'}
          </div>
        </details>
      )}
    </>
  );
}

export function PoolQualityPanel() {
  const userId = useAuthStore((s) => s.user?.id);
  const [pool, setPool] = useState<Pool>('core');
  const client = useQueryClient();
  const quality = useQuery({
    queryKey: researchKeys.quality(userId, pool),
    queryFn: () => researchApi.quality(pool),
    enabled: !!userId,
    retry: false,
    refetchInterval: ({ state }) => {
      if (!state.data?.enabled) return false;
      return state.data.sync.status === 'running' ? 2500 : 300000;
    },
  });
  const refresh = useMutation({
    mutationFn: researchApi.refreshCore,
    onSuccess: () => client.invalidateQueries({ queryKey: researchKeys.all(userId) }),
  });
  const data = quality.data;
  if (data && !data.enabled) return null;
  if (!data && !quality.isError && !quality.isPaused && pool === 'core') return null;
  const running = data?.sync.status === 'running' || refresh.isPending;
  return (
    <Card id="data-quality" className="min-w-0 space-y-4 p-4 lg:p-5">
      <div className="flex flex-wrap items-center gap-3">
        <h2 className="mr-auto inline-flex items-center gap-2 text-base font-semibold">
          <Database className="size-4 text-brand" /> 盘后数据质量
        </h2>
        <Button asChild variant="ghost" size="sm"><Link href="/brief"><Newspaper />个人早报</Link></Button>
        {pool === 'core' && (
          <Button size="sm" onClick={() => refresh.mutate()} disabled={running || !data?.summary.total || quality.isPaused}>
            <RefreshCw className={cn(running && 'animate-spin')} />{running ? '补采中' : '补采核心池'}
          </Button>
        )}
      </div>
      <div className="flex flex-wrap items-center gap-1" role="group" aria-label="股票池">
        {pools.map(({ id, name }) => (
          <button key={id} type="button" aria-pressed={pool === id} onClick={() => setPool(id)}
            className={cn('rounded-md px-3 py-1.5 text-sm font-medium',
              pool === id ? 'bg-brand text-brand-foreground' : 'text-muted-foreground hover:bg-muted')}>
            {name}
          </button>
        ))}
        <Button type="button" className="ml-auto" size="sm" variant="ghost" onClick={() => quality.refetch()}
          disabled={quality.isFetching || quality.isPaused} aria-label="刷新质量面板">
          <RefreshCw className={cn(quality.isFetching && 'animate-spin')} />
        </Button>
      </div>
      {(quality.isPaused || quality.isError) && <Notice>暂时无法连接。{data ? '正在展示上次读取的数据。' : '请恢复连接后重试。'}</Notice>}
      {pool === 'core' && refresh.isError && <Notice>{getApiErrorMessage(refresh.error, '补采请求失败，请稍后重试。')}</Notice>}
      {quality.isLoading && <p role="status" className="text-xs text-muted-foreground">正在核对该池交易日数据…</p>}
      {data && <QualityDetails data={data} />}
    </Card>
  );
}
