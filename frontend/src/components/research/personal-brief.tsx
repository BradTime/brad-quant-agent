import Link from 'next/link';
import { ArrowRight, Database, History, RefreshCw } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Card } from '@/components/ui/card';
import type { PersonalBrief } from '@/lib/api/personal-research';
import { formatAmount } from '@/lib/utils/format';
import { CloseFact, EmptyCore, localTime, MemberLabel, Notice, ResearchStamp } from './facts';

type Entry = PersonalBrief['items'][number];

function Evidence({ item, day }: { item: Entry; day: string }) {
  const { flow, financial, news } = item;
  return (
    <div className="mt-2 space-y-1 rounded-md bg-muted/60 p-3 text-xs leading-5">
      {flow?.mainNet != null ? (
        <p>主力净额 {formatAmount(flow.mainNet)} 元 · {flow.tradeDate}
          {flow.tradeDate !== day && '（非目标日）'} · {flow.source} · 可见 {localTime(flow.availableAt)}
        </p>
      ) : <p>主力净额：近 20 个交易日暂无可核实数值</p>}
      {financial?.roe != null ? (
        <p>ROE {financial.roe.toFixed(2)}% · 报告期 {financial.reportDate} · {financial.source} · 可见 {localTime(financial.availableAt)}</p>
      ) : <p>财务摘要：暂无可核实 ROE</p>}
      {news ? (
        <p>事件来源：{news.source} · 发布 {localTime(news.publishedAt)} · 入库 {localTime(news.fetchedAt)}</p>
      ) : <p>近 30 天未收录相关事件，不代表没有公告。</p>}
      <Link href={`/market/${encodeURIComponent(item.code)}`} className="inline-flex items-center gap-1 font-medium hover:underline">查看行情和公告 <ArrowRight className="size-3" /></Link>
    </div>
  );
}

function Section({ title, items, day }: { title: string; items: Entry[]; day: string }) {
  if (!items.length) return null;
  return (
    <Card className="min-w-0 divide-y overflow-hidden">
      <h2 className="flex items-center gap-2 px-5 py-4 font-semibold">{title}
        <span className="rounded-full bg-muted px-2 py-0.5 text-xs font-normal">{items.length}</span>
      </h2>
      {items.map(item => {
        const issues = [item.reason, ...item.risks].filter(Boolean);
        if (item.status === 'valid' && item.changePercent == null) issues.push('无相邻交易日收盘价，涨跌幅待核实');
        return (
          <article key={item.code} className="space-y-2 px-5 py-4 text-sm">
            <div className="flex flex-wrap justify-between gap-3">
              <div className="space-y-1">
                <MemberLabel item={item} />
                {item.netShares != null && <p className="text-xs text-muted-foreground">
                  {day} 模拟成交净变动 {item.netShares > 0 ? '+' : ''}{item.netShares} 股
                </p>}
              </div>
              <CloseFact item={item} />
            </div>
            {issues.length > 0 && <Notice>{issues.join('；')}</Notice>}
            {item.news && <p className="break-words text-sm">
              <span className="text-xs text-muted-foreground">待核实 · {localTime(item.news.publishedAt)} · </span>
              {item.news.title}
            </p>}
            <details>
              <summary className="cursor-pointer text-xs text-muted-foreground hover:text-foreground">
                资金流、财务与事件依据
              </summary>
              <Evidence item={item} day={day} />
            </details>
          </article>
        );
      })}
    </Card>
  );
}

export function PersonalBriefView({ data, refreshing, onRefresh, onArchive }: {
  data: PersonalBrief;
  refreshing: boolean;
  onRefresh: () => void;
  onArchive: (id: string) => void;
}) {
  const { delivery, items } = data;
  const holdings = items.filter(i => i.holding);
  const watched = items.filter(i => !i.holding);
  const risky = items.filter(i => i.risks.length > 0 || i.status !== 'valid');
  const deliveryStatus = {
    disabled: '定时早报未启用',
    ready: `已于 ${localTime(delivery.generatedAt)} 归档`,
    scheduled: `将在 ${delivery.scheduledFor} 生成`,
    not_run: `${delivery.scheduledFor} 未见归档，可能未运行或当时为空池`,
    holiday: '休市日不生成定时早报',
  }[delivery.status];
  return (
    <section className="space-y-4" aria-label="个人早报">
      <Card className="space-y-3 p-5">
        <div className="flex flex-wrap items-center gap-3">
          <p className="mr-auto text-sm font-medium">
            持仓 {holdings.length} 只 · 其他自选 {watched.length} 只 · 风险或缺口 {risky.length} 只
          </p>
          <Button size="sm" variant="outline" disabled={refreshing} onClick={onRefresh}>
            <RefreshCw className={refreshing ? 'animate-spin' : ''} />重读本地数据
          </Button>
        </div>
        <ResearchStamp data={data} />
        <div className="flex flex-wrap items-center gap-x-4 gap-y-2 text-xs text-muted-foreground">
          <span className="mr-auto">本地事实摘要，未调用 AI。{deliveryStatus}</span>
          {delivery.id && <button type="button" className="inline-flex items-center gap-1 text-foreground hover:underline"
            onClick={() => onArchive(delivery.id!)}><History className="size-3.5" />查看定时原文</button>}
          <Link className="inline-flex items-center gap-1 text-foreground hover:underline" href="/market#data-quality">
            <Database className="size-3.5" />数据质量
          </Link>
          <Link className="inline-flex items-center gap-1 text-foreground hover:underline" href="/market#personal-review">
            个人复盘 <ArrowRight className="size-3.5" />
          </Link>
        </div>
        {['failed', 'partial', 'interrupted'].includes(data.syncStatus) && <Notice>
          最近一次同步未完整成功。请核对每只股票的行情日期，旧价不代表目标日收盘。
        </Notice>}
        {!items.length && <EmptyCore />}
      </Card>
      <Section title="模拟持仓与风险" items={holdings} day={data.tradeDate} />
      <Section title="其他自选动态" items={watched} day={data.tradeDate} />
      <p className="text-xs leading-5 text-muted-foreground">按本地未复权日线比较，除权除息可能影响涨跌幅。事件仅供核实，不构成投资建议。</p>
    </section>
  );
}
