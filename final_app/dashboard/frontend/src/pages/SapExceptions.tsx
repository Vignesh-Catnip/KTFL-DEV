import { useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { api, type SapExceptionRow } from '../api'
import { useAuth } from '../auth'
import { Icon, ICONS, MiroTag, Stat, dt, inr, useToast } from '../ui'

const KINDS = [['', 'All'], ['ALREADY_POSTED', 'Already posted'], ['SAP_ERROR', 'SAP error'], ['SAVE_UNKNOWN', 'Unknown - check SAP'], ['DATA_REVIEW', 'Robot review']] as const
const KIND_CLS: Record<string, string> = { ALREADY_POSTED: 'info', SAP_ERROR: 'fail', SAVE_UNKNOWN: 'blocked', DATA_REVIEW: 'review' }

export default function SapExceptions() {
  const nav = useNavigate()
  const toast = useToast()
  const { can } = useAuth()
  const [kind, setKind] = useState('')
  const [d, setD] = useState<Awaited<ReturnType<typeof api.sapExceptions>> | null>(null)
  const [all, setAll] = useState<Record<string, number>>({})
  const [err, setErr] = useState('')
  const load = () => api.sapExceptions(kind || undefined).then(x => { setD(x); if (!kind) setAll(x.counts); setErr('') }).catch(e => setErr(e.message))
  useEffect(() => { load(); const t = setInterval(load, 20000); return () => clearInterval(t) }, [kind])
  const n = (k: string) => (kind ? all[k] : d?.counts[k]) ?? 0
  const total = Object.values(kind ? all : d?.counts ?? {}).reduce((a, b) => a + b, 0)

  const requeue = async (i: SapExceptionRow) => {
    try { await api.requeue(i.id); toast('Re-queued', 'The robot will try this invoice again'); load() }
    catch (e) { toast('Could not re-queue', (e as Error).message, true) }
  }
  const canRequeue = (i: SapExceptionRow) => can('approver') && i.requeueable && ['FAILED', 'REVIEW'].includes(i.miro_status ?? '')

  return (
    <section>
      <div className="crumb">Finance Operations&nbsp; / &nbsp;<b>SAP Exception</b></div>
      <div className="page-head">
        <div><h1>SAP Exception</h1><p>Every invoice the robot could not post - whatever the SAP error was - and invoices that SAP says are already posted, kept here for tracking.</p></div>
        <div style={{ display: 'flex', gap: 8 }}>
          <button className="btn" onClick={() => api.download('/api/sap-exceptions/export.csv' + (kind ? `?kind=${kind}` : ''), 'sap_exceptions.csv')}><Icon d={ICONS.dl} size={15} />Export CSV</button>
          <button className="btn" onClick={load}><Icon d={ICONS.refresh} size={15} />Refresh</button>
        </div>
      </div>
      {err && <div className="err">{err}</div>}
      <div className="stats">
        <Stat cls="a" label="All SAP exceptions" value={total} />
        <Stat cls="b" label="Already posted in SAP" value={n('ALREADY_POSTED')} sub="duplicate - journal entry known" />
        <Stat cls="c" label="SAP posting errors" value={n('SAP_ERROR') + n('DATA_REVIEW')} subCls="warn" sub="failed / robot review" />
        <Stat cls="d" label="Unknown - check SAP" value={n('SAVE_UNKNOWN')} subCls="warn" sub="saved? verify in MIR4 / FB03" />
      </div>
      <div className="panel">
        <div className="tabs">
          {KINDS.map(([v, l]) => (
            <button key={v} className={'tabbtn' + (kind === v ? ' on' : '')} onClick={() => setKind(v)}>{l}{v && <span className="n">{n(v)}</span>}</button>
          ))}
        </div>
        <table>
          <thead><tr><th>Invoice</th><th>Vendor</th><th>PO / GRN</th><th>Plant</th><th style={{ textAlign: 'right' }}>Amount</th><th>Exception</th><th>Posting status</th><th>SAP message / reason</th><th>Updated</th><th></th></tr></thead>
          <tbody>
            {d?.items.map(i => (
              <tr key={i.id}>
                <td className="mono poref click" style={{ cursor: 'pointer' }} onClick={() => nav(`/invoice/${i.id}`, { state: { from: '/sap-exceptions' } })}>{i.invoice_number || i.filename}</td>
                <td className="vend"><b>{i.vendor}</b></td>
                <td className="poref">{i.po_number}<span>{i.grn_number}</span></td>
                <td>{i.plant_code || '—'}</td>
                <td className="amt num" style={{ textAlign: 'right' }}>{inr(i.total)}</td>
                <td>
                  <span className={'tag ' + (KIND_CLS[i.kind] ?? 'grey')}>{i.kind_label}</span>
                  {i.existing_journal && <div className="muted mono" style={{ fontSize: 12, marginTop: 4 }}>Journal entry {i.existing_journal} / {i.existing_year}</div>}
                </td>
                <td><MiroTag s={i.miro_status} />{!!i.miro_attempts && <span className="muted" style={{ marginLeft: 6, fontSize: 12 }}>×{i.miro_attempts}</span>}</td>
                <td className="issue" title={i.sap_message}>{i.reason}</td>
                <td className="date">{dt(i.miro_updated_at ?? i.pushed_at)}</td>
                <td className="row-actions">
                  <button className="btn sm" onClick={() => nav(`/invoice/${i.id}`, { state: { from: '/sap-exceptions' } })}>Open</button>
                  {canRequeue(i) && <button className="btn sm" onClick={() => requeue(i)}>Re-queue</button>}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        {d && d.items.length === 0 && <div className="empty">No SAP exceptions{kind ? ' of this type' : ''}.</div>}
        {!d && !err && <div className="empty"><span className="spin" /></div>}
      </div>
    </section>
  )
}
