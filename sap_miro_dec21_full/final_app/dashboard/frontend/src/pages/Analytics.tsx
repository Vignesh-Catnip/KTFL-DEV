import { useEffect, useState } from 'react'
import { api, type DashboardSummary } from '../api'
import { BarChart, Donut, HBar, Legend, LineChart, PALETTE } from '../charts'
import { Icon, ICONS, inr, useToast } from '../ui'

const PERIODS = [['day', 'Daily'], ['week', 'Weekly'], ['month', 'Monthly'], ['year', 'Yearly']] as const
const SPAN: Record<string, string> = { day: 'last 14 days', week: 'last 12 weeks', month: 'last 12 months', year: 'last 5 years' }

function Kpi({ label, value, tone }: { label: string; value: number; tone: string }) {
  return (
    <div className="panel" style={{ padding: '14px 18px', flex: '1 1 180px', borderLeft: `4px solid ${tone}` }}>
      <div className="muted" style={{ fontSize: 11, textTransform: 'uppercase', letterSpacing: '.06em', fontWeight: 700 }}>{label}</div>
      <div style={{ fontSize: 28, fontWeight: 700, marginTop: 2 }} data-testid={`kpi-${label}`}>{value.toLocaleString('en-IN')}</div>
    </div>
  )
}

export default function Analytics() {
  const toast = useToast()
  const [period, setPeriod] = useState<string>('day')
  const [d, setD] = useState<DashboardSummary | null>(null)
  const [err, setErr] = useState('')
  const [view, setView] = useState<'powerbi' | 'builtin'>('powerbi')
  useEffect(() => {
    let live = true
    const load = () => api.dashboard(period).then(x => { if (live) { setD(x); setErr('') } }).catch(e => live && setErr(e.message))
    load()
    const t = setInterval(load, 30000)
    return () => { live = false; clearInterval(t) }
  }, [period])

  const exportCsv = () => api.download(`/api/dashboard/export.csv?period=${period}`, `dashboard_${period}.csv`).catch(e => toast('Export failed', (e as Error).message, true))
  const pbi = d?.powerbi_url || null
  const showPbi = !!pbi && view === 'powerbi'

  return (
    <section>
      <div className="crumb">Finance Operations&nbsp; / &nbsp;<b>Dashboard</b></div>
      <div className="page-head">
        <div><h1>Dashboard</h1><p>Invoice processing overview · {SPAN[period]}.</p></div>
        <div className="no-print" style={{ display: 'flex', gap: 10, alignItems: 'center', flexWrap: 'wrap' }}>
          <div className="seg" role="tablist" aria-label="Period">
            {PERIODS.map(([k, l]) => <button key={k} className={period === k ? 'on' : ''} onClick={() => setPeriod(k)} role="tab" aria-selected={period === k}>{l}</button>)}
          </div>
          <button className="btn" onClick={exportCsv}><Icon d={ICONS.dl} size={15} />Export CSV</button>
          <button className="btn" onClick={() => window.print()}>Print / PDF</button>
        </div>
      </div>
      {err && <div className="err">{err}</div>}
      {!d ? <div className="empty"><span className="spin" /></div> : (
        <>
          <div style={{ display: 'flex', gap: 14, flexWrap: 'wrap', marginBottom: 6 }}>
            <Kpi label="Total processed" value={d.kpi.processed} tone="#006CB7" />
            <Kpi label="Posted successfully" value={d.kpi.posted} tone="#1a8a4a" />
            <Kpi label="Mismatched" value={d.kpi.mismatched} tone="#c98a00" />
            <Kpi label="Duplicate" value={d.kpi.duplicate} tone="#6b4fbb" />
          </div>
          {pbi && (
            <div className="no-print" style={{ margin: '12px 0' }}>
              <div className="seg"><button className={view === 'powerbi' ? 'on' : ''} onClick={() => setView('powerbi')}>Power BI</button>
                <button className={view === 'builtin' ? 'on' : ''} onClick={() => setView('builtin')}>Built-in charts</button></div>
            </div>
          )}
          {showPbi ? (
            <div className="panel" style={{ marginTop: 12, overflow: 'hidden' }}>
              <iframe className="pbi-frame" title="Power BI dashboard" src={pbi!} allowFullScreen />
            </div>
          ) : (
            <>
              {!pbi && <div className="panel no-print" style={{ padding: 12, marginTop: 12 }}>
                Power BI link is not set yet - showing the built-in charts. Set <span className="mono">POWERBI_EMBED_URL</span> in the backend <span className="mono">.env</span> to show your Power BI report here.</div>}
              <div className="chart-grid">
                <div className="chart-card wide">
                  <h3>Processed vs posted</h3><div className="cap">Invoices received and invoices posted in SAP</div>
                  <LineChart labels={d.labels} series={[{ name: 'Processed', data: d.series.processed, color: PALETTE[0] }, { name: 'Posted', data: d.series.posted, color: PALETTE[1] }]} />
                  <Legend items={[{ name: 'Processed', color: PALETTE[0] }, { name: 'Posted', color: PALETTE[1] }]} />
                </div>
                <div className="chart-card">
                  <h3>Mismatched and duplicate</h3><div className="cap">Invoices that need a person, and duplicates</div>
                  <BarChart labels={d.labels} series={[{ name: 'Mismatched', data: d.series.mismatched, color: PALETTE[2] }, { name: 'Duplicate', data: d.series.duplicate, color: PALETTE[4] }]} />
                  <Legend items={[{ name: 'Mismatched', color: PALETTE[2] }, { name: 'Duplicate', color: PALETTE[4] }]} />
                </div>
                <div className="chart-card">
                  <h3>Where the invoices are now</h3><div className="cap">Status of the invoices in this period</div>
                  <Donut items={d.status_split} />
                </div>
                <div className="chart-card">
                  <h3>Top mismatch reasons</h3><div className="cap">Why invoices went to reconciliation</div>
                  {d.reasons.length ? <HBar items={d.reasons} /> : <div className="muted">No mismatches in this period.</div>}
                </div>
                <div className="chart-card">
                  <h3>Value posted</h3><div className="cap">Invoice value posted in SAP ({inr(d.value_posted.reduce((a, b) => a + b, 0))})</div>
                  <BarChart labels={d.labels} series={[{ name: 'Value', data: d.value_posted, color: PALETTE[0] }]} />
                </div>
              </div>
            </>
          )}
        </>
      )}
    </section>
  )
}
