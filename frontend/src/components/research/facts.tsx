import Link from 'next/link';
import { AlertTriangle, ArrowUpRight } from 'lucide-react';
import type { ResearchMember, ResearchTimes } from '@/lib/api/personal-research';
import { MARKET_TZ } from '@/lib/constants/market-tz';
import { cn } from '@/lib/utils';

const formatter = new Intl.DateTimeFormat('zh-CN', {
  timeZone: MARKET_TZ, month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit',
  hour12: false,
});

export function localTime(value?: string | null) {
  return value ? formatter.format(new Date(value)) : '暂无';
}

export function ResearchStamp({ data }: { data: ResearchTimes }) {
  return (
    <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground">
      <span>行情目标日 <b className="font-medium text-foreground">{data.tradeDate}</b>
        {data.marketState === 'holiday' ? ' · 休市' : data.marketState === 'before_close' ? ' · 上个交易日' : ''}
      </span>
      <span>最近同步 {localTime(data.lastSyncedAt)}</span>
      <span>生成 {localTime(data.generatedAt)} · 上海时间</span>
    </div>
  );
}

export function Notice({ children }: { children: React.ReactNode }) {
  return (
    <div role="status" className="flex items-start gap-2 rounded-md border border-amber-500/30 bg-amber-500/10 p-3 text-xs leading-5 text-foreground">
      <AlertTriangle className="mt-0.5 size-4 shrink-0 text-amber-600" />
      <div>{children}</div>
    </div>
  );
}

export function EmptyCore() {
  return (
    <div className="py-5 text-center text-sm text-muted-foreground">
      暂无标的。请到看盘页
      <Link className="mx-1 font-medium text-foreground underline underline-offset-4" href="/market#stock-search">添加自选</Link>
      或查看
      <Link className="ml-1 font-medium text-foreground underline underline-offset-4" href="/sim">模拟持仓</Link>。
    </div>
  );
}

export function StockLink({ code, name }: { code: string; name: string }) {
  return (
    <Link href={`/market/${encodeURIComponent(code)}`} className="group inline-flex items-center gap-1.5 hover:underline">
      <span className="font-medium">{name || code}</span>
      {name && name !== code && <span className="font-mono text-xs text-muted-foreground">{code}</span>}
      <ArrowUpRight className="size-3.5 text-muted-foreground group-hover:text-foreground" />
    </Link>
  );
}

export function MemberLabel({ item }: { item: ResearchMember }) {
  return (
    <div className="flex flex-wrap items-center gap-2">
      <StockLink code={item.code} name={item.name} />
      {item.holding && <span className="rounded bg-brand-soft px-1.5 py-0.5 text-xs">持仓 {item.quantity} 股</span>}
      {item.watchlist && <span className="rounded bg-muted px-1.5 py-0.5 text-xs text-muted-foreground">自选</span>}
    </div>
  );
}

export function Change({ percent }: { percent: number | null }) {
  if (percent == null) return <span className="text-muted-foreground">—</span>;
  return <span className={cn('tnum', percent > 0 ? 'text-up' : percent < 0 ? 'text-down' : '')}>
    {percent > 0 ? '+' : ''}{percent.toFixed(2)}%
  </span>;
}

export function CloseFact({ item }: { item: ResearchMember }) {
  const bar = item.latest;
  return (
    <div>
      {bar ? (
        <>
          <span className="tnum">{bar.close.toFixed(2)} 元</span>
          {item.status === 'valid' ? <> · <Change percent={item.changePercent} /></> : ' · 旧价'}
          <div className="mt-0.5 text-xs text-muted-foreground">
            {bar.tradeDate} · {bar.source} · 同步 {localTime(bar.fetchedAt)}
          </div>
        </>
      ) : <span className="text-xs text-muted-foreground">暂无可核实收盘价</span>}
    </div>
  );
}
