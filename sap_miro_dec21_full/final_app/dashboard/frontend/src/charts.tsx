/** Small dependency-free SVG charts for the Dashboard page. */
export const PALETTE = ['#006CB7', '#1a8a4a', '#c98a00', '#b3261e', '#6b4fbb', '#7a7a7a']

const W = 560, H = 230, PL = 44, PR = 12, PT = 12, PB = 30

function niceMax(v: number) {
  if (v <= 5) return 5
  const p = Math.pow(10, Math.floor(Math.log10(v)))
  return Math.ceil(v / p) * p
}
const short = (v: number) => (v >= 1e7 ? (v / 1e7).toFixed(1) + 'Cr' : v >= 1e5 ? (v / 1e5).toFixed(1) + 'L' : v >= 1e3 ? (v / 1e3).toFixed(v % 1e3 ? 1 : 0) + 'k' : String(v))

function Axes({ labels, max, fmt }: { labels: string[]; max: number; fmt: (v: number) => string }) {
  const step = Math.max(1, Math.ceil(labels.length / 8))
  const x = (i: number) => PL + ((W - PL - PR) / labels.length) * (i + 0.5)
  return (
    <g fontSize="10" fill="#666">
      {[0, 0.25, 0.5, 0.75, 1].map(t => {
        const y = PT + (H - PT - PB) * (1 - t)
        return <g key={t}><line x1={PL} x2={W - PR} y1={y} y2={y} stroke="#e6e6e6" /><text x={PL - 6} y={y + 3} textAnchor="end">{fmt(max * t)}</text></g>
      })}
      {labels.map((l, i) => i % step === 0 && <text key={i} x={x(i)} y={H - 10} textAnchor="middle">{l}</text>)}
    </g>
  )
}

export function Legend({ items }: { items: { name: string; color: string }[] }) {
  return <div className="chart-legend">{items.map(i => <span key={i.name}><i style={{ background: i.color }} />{i.name}</span>)}</div>
}

export type Series = { name: string; data: number[]; color: string }

export function LineChart({ labels, series, fmt = short }: { labels: string[]; series: Series[]; fmt?: (v: number) => string }) {
  const max = niceMax(Math.max(0, ...series.flatMap(s => s.data)))
  const x = (i: number) => PL + ((W - PL - PR) / labels.length) * (i + 0.5)
  const y = (v: number) => PT + (H - PT - PB) * (1 - v / max)
  return (
    <>
      <svg viewBox={`0 0 ${W} ${H}`} className="chart-svg" role="img" aria-label={series.map(s => s.name).join(' / ')}>
        <Axes labels={labels} max={max} fmt={fmt} />
        {series.map(s => (
          <g key={s.name}>
            <polyline fill="none" stroke={s.color} strokeWidth="2" points={s.data.map((v, i) => `${x(i)},${y(v)}`).join(' ')} />
            {s.data.map((v, i) => <circle key={i} cx={x(i)} cy={y(v)} r="2.5" fill={s.color}><title>{`${s.name} · ${labels[i]}: ${v}`}</title></circle>)}
          </g>
        ))}
      </svg>
      {series.length > 1 && <Legend items={series} />}
    </>
  )
}

export function BarChart({ labels, series, fmt = short }: { labels: string[]; series: Series[]; fmt?: (v: number) => string }) {
  const max = niceMax(Math.max(0, ...series.flatMap(s => s.data)))
  const slot = (W - PL - PR) / labels.length
  const bw = Math.max(2, Math.min(26, (slot * 0.7) / series.length))
  const y = (v: number) => PT + (H - PT - PB) * (1 - v / max)
  return (
    <>
      <svg viewBox={`0 0 ${W} ${H}`} className="chart-svg" role="img" aria-label={series.map(s => s.name).join(' / ')}>
        <Axes labels={labels} max={max} fmt={fmt} />
        {labels.map((l, i) => series.map((s, k) => {
          const x0 = PL + slot * i + slot / 2 - (bw * series.length) / 2 + bw * k
          const h = Math.max(0, (H - PB) - y(s.data[i]))
          return <rect key={`${i}-${k}`} x={x0} y={y(s.data[i])} width={bw - 1} height={h} fill={s.color} rx="2"><title>{`${s.name} · ${l}: ${s.data[i]}`}</title></rect>
        }))}
      </svg>
      {series.length > 1 && <Legend items={series} />}
    </>
  )
}

export function Donut({ items }: { items: { label: string; count: number }[] }) {
  const total = items.reduce((a, b) => a + b.count, 0)
  if (!total) return <div className="empty">No invoices in this period.</div>
  const R = 60, C = 2 * Math.PI * R
  let off = 0
  return (
    <div style={{ display: 'flex', alignItems: 'center', gap: 22, flexWrap: 'wrap', justifyContent: 'center' }}>
      <svg viewBox="0 0 160 160" width="170" height="170" role="img" aria-label="Invoice status split">
        <g transform="rotate(-90 80 80)">
          {items.map((it, i) => {
            const len = (it.count / total) * C
            const el = <circle key={it.label} cx="80" cy="80" r={R} fill="none" stroke={PALETTE[i % PALETTE.length]} strokeWidth="24"
              strokeDasharray={`${len} ${C - len}`} strokeDashoffset={-off}><title>{`${it.label}: ${it.count}`}</title></circle>
            off += len
            return el
          })}
        </g>
        <text x="80" y="78" textAnchor="middle" fontSize="22" fontWeight="700">{total}</text>
        <text x="80" y="95" textAnchor="middle" fontSize="10" fill="#666">invoices</text>
      </svg>
      <div className="chart-legend col">
        {items.map((it, i) => <span key={it.label}><i style={{ background: PALETTE[i % PALETTE.length] }} />{it.label} <b>{it.count}</b> <em>{Math.round((it.count / total) * 100)}%</em></span>)}
      </div>
    </div>
  )
}

export function HBar({ items }: { items: { label: string; count: number }[] }) {
  const max = Math.max(1, ...items.map(i => i.count))
  if (!items.length) return <div className="empty">No mismatches in this period.</div>
  return (
    <div className="hbars">
      {items.map(it => (
        <div key={it.label} className="hbar">
          <span className="hl" title={it.label}>{it.label}</span>
          <span className="ht"><span style={{ width: `${(it.count / max) * 100}%` }} /></span>
          <b>{it.count}</b>
        </div>
      ))}
    </div>
  )
}
