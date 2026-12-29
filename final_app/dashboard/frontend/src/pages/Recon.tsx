import { Fragment, useCallback, useEffect, useRef, useState } from 'react'
import { useLocation, useNavigate, useParams } from 'react-router-dom'
import { api, type CompareRow, type CompareLine, type InvoiceDetail, type LensBox, type LensRect, type LensResult } from '../api'
import { useAuth } from '../auth'
import { Icon, ICONS, MiroTag, QueueTag, dt, inr, useToast } from '../ui'

const EDITABLE: Record<string, string> = {
  po_number: 'po_number', grn_number: 'grn_number', hsn_sac: 'hsn_sac',
  invoice_date: 'invoice_date', invoice_number: 'invoice_number', vendor: 'vendor',
  gstin: 'gstin', subtotal: 'subtotal', cgst: 'cgst', sgst: 'sgst', igst: 'igst',
  total: 'total', gst_tax_code: 'gst_tax_code',
}

/** SAC codes starting with 99 = service codes — flag on material invoice */
const isSacServiceCode = (hsn: string | null) => hsn ? /^99/.test(hsn.trim()) : false
const isSub = (po?: string | null) => /^83\d{8}$/.test((po ?? '').trim())
const RESOLUTIONS = [
  ['Invoice corrected to GRN', false], ['Accept variance - approved deviation', true],
  ['Raise query with vendor', false], ['Debit note requested', false],
] as const

function Stat({ s }: { s: CompareRow['status'] }) {
  if (s === 'OK') return <span className="mstat ok" title="Matches"><Icon d={ICONS.check} size={14} /></span>
  if (s === 'NA') return <span className="mstat na">–</span>
  return <span className="mstat bad" title={s === 'MISSING' ? 'Missing' : 'Does not match'}><Icon d={ICONS.x} size={14} /></span>
}

interface LensProps { on: boolean; boxes: LensBox[]; busy: boolean; onToggle: () => void; onSelect: (r: LensRect) => void; onBox: (b: LensBox) => void }

/** Pan / zoom / rotate image. Toolbar: − + (wheel), Fit page, Fit width, ⟲ ⟳ (also R / Shift+R), 180°. Drag to move,
 *  double-click = 2.5x. Rotation re-fits the page, so a sideways scan is readable after one click.
 *  With `lens` there is a Scan button: drag a box around a number (PO / GRN, even handwritten) or click one of the
 *  outlined printed numbers. Boxes are kept as fractions of the image, so they stay put when the page is rotated or zoomed. */
function PanZoom({ src, alt, full, onFull, lens }: { src: string; alt: string; full?: boolean; onFull?: () => void; lens?: LensProps }) {
  const box = useRef<HTMLDivElement>(null)
  const page = useRef<HTMLDivElement>(null)
  const [nat, setNat] = useState({ w: 0, h: 0 })
  const [bw, setBw] = useState({ w: 1, h: 1 })
  const [rot, setRot] = useState(0)
  const [z, setZ] = useState(1)
  const [pos, setPos] = useState({ x: 0, y: 0 })
  const [drag, setDrag] = useState<{ x: number; y: number; px: number; py: number } | null>(null)
  const [selA, setSelA] = useState<{ x: number; y: number } | null>(null)      // lens: start corner (image fractions)
  const [sel, setSel] = useState<LensRect | null>(null)
  const clamp = (v: number) => Math.min(8, Math.max(0.2, v))
  useEffect(() => { setZ(1); setPos({ x: 0, y: 0 }); setSel(null) }, [src])
  useEffect(() => { if (!lens?.on) { setSel(null); setSelA(null) } }, [lens?.on])
  useEffect(() => {
    const el = box.current
    if (!el) return
    const ro = new ResizeObserver(() => setBw({ w: el.clientWidth || 1, h: el.clientHeight || 1 }))
    ro.observe(el)
    const wheel = (e: WheelEvent) => { e.preventDefault(); setZ(v => clamp(v * (e.deltaY < 0 ? 1.12 : 1 / 1.12))) }
    el.addEventListener('wheel', wheel, { passive: false })     // non-passive: stop the page from scrolling
    return () => { ro.disconnect(); el.removeEventListener('wheel', wheel) }
  }, [])
  useEffect(() => {
    if (!full) return
    const k = (e: KeyboardEvent) => {
      if (e.key === '+' || e.key === '=') setZ(v => clamp(v * 1.25))
      if (e.key === '-') setZ(v => clamp(v / 1.25))
      if (e.key === 'r') setRot(v => (v + 90) % 360)
      if (e.key === 'R') setRot(v => (v + 270) % 360)
      if (e.key === '0') { setZ(1); setPos({ x: 0, y: 0 }) }
    }
    window.addEventListener('keydown', k)
    return () => window.removeEventListener('keydown', k)
  }, [full])
  const sideways = rot % 180 !== 0
  const rw = sideways ? nat.h : nat.w, rh = sideways ? nat.w : nat.h        // size of the page after rotation
  const fit = rw && rh ? Math.min(bw.w / rw, bw.h / rh) : 1                  // scale that shows the whole page
  const fitW = rw ? bw.w / rw : 1
  const scale = fit * z
  const turn = (d: number) => { setRot(v => (v + d + 360) % 360); setZ(1); setPos({ x: 0, y: 0 }) }
  const reset = () => { setZ(1); setPos({ x: 0, y: 0 }) }
  const widthFit = () => { setZ(fit ? fitW / fit : 1); setPos({ x: 0, y: 0 }) }
  const stop = (e: React.MouseEvent) => e.stopPropagation()
  /** screen point -> position on the (unrotated) image as fractions 0..1, for any rotation */
  const toImg = (cx: number, cy: number) => {
    const r = page.current!.getBoundingClientRect()
    const fx = (cx - r.left) / r.width, fy = (cy - r.top) / r.height
    const c = (v: number) => Math.min(1, Math.max(0, v))
    if (rot === 90) return { x: c(fy), y: c(1 - fx) }
    if (rot === 180) return { x: c(1 - fx), y: c(1 - fy) }
    if (rot === 270) return { x: c(1 - fy), y: c(fx) }
    return { x: c(fx), y: c(fy) }
  }
  const lensOn = !!lens?.on
  const down = (e: React.MouseEvent) => {
    if (lensOn && !lens?.busy) { setSelA(toImg(e.clientX, e.clientY)); setSel(null); return }
    setDrag({ x: e.clientX, y: e.clientY, px: pos.x, py: pos.y })
  }
  const move = (e: React.MouseEvent) => {
    if (selA) {
      const b = toImg(e.clientX, e.clientY)
      setSel({ x: Math.min(selA.x, b.x), y: Math.min(selA.y, b.y), w: Math.abs(b.x - selA.x), h: Math.abs(b.y - selA.y) })
    } else if (drag) setPos({ x: drag.px + e.clientX - drag.x, y: drag.py + e.clientY - drag.y })
  }
  const up = () => {
    if (selA) {
      setSelA(null)
      if (sel && sel.w > 0.004 && sel.h > 0.003) lens?.onSelect(sel)
      else setSel(null)
    }
    setDrag(null)
  }
  const pct = (v: number) => `${(v * 100).toFixed(3)}%`
  return (
    <div className={`pz${full ? ' pz-full' : ''}`}>
      <div className="pz-bar" onClick={stop} onMouseDown={stop}>
        <button className="btn sm" onClick={() => setZ(v => clamp(v / 1.25))} aria-label="Zoom out" title="Zoom out (-)">−</button>
        <span className="pz-pct">{Math.round(scale * 100)}%</span>
        <button className="btn sm" onClick={() => setZ(v => clamp(v * 1.25))} aria-label="Zoom in" title="Zoom in (+)">+</button>
        <button className="btn sm" onClick={reset} title="Fit whole page (0)">Fit</button>
        <button className="btn sm" onClick={widthFit} title="Fit page width">Width</button>
        <button className="btn sm" onClick={() => turn(-90)} aria-label="Rotate left" title="Rotate left (Shift+R)">⟲ 90°</button>
        <button className="btn sm" onClick={() => turn(90)} aria-label="Rotate right" title="Rotate right (R)">⟳ 90°</button>
        <button className="btn sm" onClick={() => turn(180)} title="Turn upside down">180°</button>
        {lens && <button className={'btn sm' + (lens.on ? ' primary' : '')} onClick={lens.onToggle} aria-pressed={lens.on}
          title="Scan: draw a box around a PO / GRN number (even handwritten) to read it">🔍 Scan</button>}
        {onFull && <button className="btn sm" onClick={onFull} title="Full screen">⤢</button>}
      </div>
      <div className="pz-stage" ref={box}
        onMouseDown={down} onMouseMove={move} onMouseUp={up} onMouseLeave={up}
        onDoubleClick={() => { if (!lensOn) (z === 1 ? setZ(2.5) : reset()) }}
        style={{ cursor: lensOn ? 'crosshair' : drag ? 'grabbing' : 'grab' }}>
        <div className="pz-page" ref={page}
          style={{ width: nat.w || undefined, height: nat.h || undefined,
                   transform: `translate(-50%, -50%) translate(${pos.x}px, ${pos.y}px) rotate(${rot}deg) scale(${scale})`,
                   transition: drag || selA ? 'none' : 'transform 0.15s ease' }}>
          <img src={src} alt={alt} draggable={false}
            onLoad={e => setNat({ w: e.currentTarget.naturalWidth, h: e.currentTarget.naturalHeight })} />
          {lensOn && (
            <div className={'pz-lens' + (lens?.busy ? ' busy' : '')}>
              {lens?.boxes.map((b, i) => (
                <button key={i} type="button" className={'pz-nbox ' + (b.kind === 'GRN' ? 'grn' : b.kind === 'PO' ? 'po' : 'oth')}
                  style={{ left: pct(b.x - 0.004), top: pct(b.y - 0.003), width: pct(b.w + 0.008), height: pct(b.h + 0.006) }}
                  title={`${b.kind === 'GRN' ? 'GRN' : b.kind === 'PO' ? 'PO' : 'Number'} ${b.value} - click to use`}
                  onMouseDown={stop} onClick={e => { e.stopPropagation(); lens.onBox(b) }} />
              ))}
              {sel && <div className="pz-sel" style={{ left: pct(sel.x), top: pct(sel.y), width: pct(sel.w), height: pct(sel.h) }} />}
            </div>
          )}
        </div>
      </div>
    </div>
  )
}

/** full-screen viewer: PanZoom + page arrows, ← → pages, Esc closes */
function Viewer({ id, page, pages, onClose, onPage }: { id: number; page: number; pages: number; onClose: () => void; onPage: (p: number) => void }) {
  const [src, setSrc] = useState('')
  useEffect(() => {
    let url = ''
    setSrc('')
    api.blobUrl(`/api/invoices/${id}/page/${page}.png?zoom=3`).then(u => { url = u; setSrc(u) }).catch(() => setSrc(''))
    return () => { if (url) URL.revokeObjectURL(url) }
  }, [id, page])
  useEffect(() => {
    const k = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
      if (e.key === 'ArrowRight' && page < pages) onPage(page + 1)
      if (e.key === 'ArrowLeft' && page > 1) onPage(page - 1)
    }
    window.addEventListener('keydown', k)
    return () => window.removeEventListener('keydown', k)
  }, [page, pages, onClose, onPage])
  const openPdf = async () => { const u = await api.blobUrl(`/api/invoices/${id}/file`); window.open(u, '_blank') }
  return (
    <div className="viewer" role="dialog" aria-label="Invoice viewer">
      <div className="viewer-bar">
        {pages > 1 && <><button className="btn sm" disabled={page <= 1} onClick={() => onPage(page - 1)}>‹</button><span>Page {page} / {pages}</span><button className="btn sm" disabled={page >= pages} onClick={() => onPage(page + 1)}>›</button></>}
        <button className="btn sm" onClick={openPdf}>Open PDF</button>
        <button className="btn sm" onClick={onClose}>Close ✕</button>
      </div>
      <div className="viewer-stage2">{src ? <PanZoom src={src} alt={`Invoice page ${page}`} full /> : <span className="spin" />}</div>
    </div>
  )
}

/** HSN codes of the same family agree (7228 == 72284000) - same rule as the backend (>= 4 common digits) */
const hsnDigits = (v: string | null | undefined) => String(v ?? '').replace(/\D/g, '')
function hsnDiffers(a: string | null | undefined, b: string | null | undefined): boolean {
  const x = hsnDigits(a), y = hsnDigits(b)
  if (!x || !y) return false
  const n = Math.min(x.length, y.length)
  return !(n >= 4 && x.slice(0, n) === y.slice(0, n))
}

/** GRN: where the value came from - always stated; a SQL value is never shown as "extracted from the invoice" */
const GRN_MSG: Record<string, [string, string]> = {
  BOTH: ['ok', 'GRN Number extracted successfully from Invoice.'],
  INVOICE_ONLY: ['ok', 'GRN Number extracted successfully from Invoice.'],
  SQL_FALLBACK: ['info', 'GRN Number could not be extracted from the invoice. Retrieved from SQL Server (DATALAKE) using PO Number and Line Item Text.'],
  DATALAKE_ONLY: ['info', 'GRN Number could not be extracted from the invoice. Retrieved from SQL Server (DATALAKE) using PO Number and Line Item Text.'],
  AMBIGUOUS: ['warn', 'GRN Number could not be extracted from the invoice and several GRNs in SQL Server (DATALAKE) match this PO / line items. None was chosen - marked for REVIEW, please enter the correct GRN.'],
  MANUAL: ['ok', 'GRN Number entered manually.'],
  NONE: ['warn', 'GRN Number could not be extracted from the invoice and no matching GRN was found in SQL Server (DATALAKE).'],
}

/** HSN display: single code or multiple codes shown cleanly as tags */
function HsnDisplay({ value }: { value: string | null | undefined }) {
  if (!value) return <div className="cellbox mono">—</div>
  const codes = value.split(/[|,;]/).map(s => s.trim()).filter(Boolean)
  if (codes.length <= 1) return <div className="cellbox mono">{value || '—'}</div>
  return (
    <div className="cellbox" style={{ display: 'flex', flexWrap: 'wrap', gap: 3, padding: '3px 6px' }}>
      {codes.map((c, i) => (
        <span key={i} style={{ background: '#e8f4f8', borderRadius: 3, padding: '1px 5px', fontSize: 11.5, fontFamily: 'monospace' }}>{c}</span>
      ))}
    </div>
  )
}

const KIND_LABEL: Record<string, string> = { PO: 'PO number', GRN: 'GRN number', SERVICE_PO: 'Service PO (81/82/83)', OTHER: 'Not a PO / GRN pattern' }

function LensPanel({ res, busy, err, writable, onApply, onClose, canDetect, detecting, onDetect, detectMsg, target }: {
  target: 'PO' | 'GRN' | null; res: LensResult | null; busy: boolean; err: string; writable: boolean; onApply: (kind: 'PO' | 'GRN', v: string) => void; onClose: () => void
  canDetect: boolean; detecting: boolean; onDetect: () => void; detectMsg: string
}) {
  return (
    <div className="lens-panel">
      <div className="lens-h">
        <b>{target ? `🔍 Scan for ${target} field` : '🔍 Scan'}</b>
        {canDetect && <button className="btn sm" onClick={onDetect} disabled={detecting || busy} title="The AI outlines PO / GRN numbers on this page. Outlines are approximate - check them.">{detecting ? <><span className="spin" /> AI is looking…</> : '✨ Detect with AI'}</button>}
        <span className="muted" style={{ fontSize: 11.5, flex: 1 }}>{detectMsg}</span>
        <button className="btn sm ghost" onClick={onClose} aria-label="Close scan">✕</button>
      </div>
      {busy ? <div className="muted"><span className="spin" /> Reading the selected area…</div>
        : err ? <div className="err" style={{ margin: 0 }}>{err}</div>
        : !res ? <div className="muted">{target ? `Draw a box around the ${target} number - only the digits inside the box are read and put into the ${target} field.` : 'Draw a box around the PO / GRN number.'}</div>
        : !res.candidates.length ? (
          <div className="muted">{res.crop && <img className="lens-crop" src={`data:image/png;base64,${res.crop}`} alt="Captured area" />}No number found in that box. Draw the box a little bigger around the digits.{res.ai_raw && <div style={{ fontSize: 11.5, marginTop: 4 }}>AI read: <span className="mono">{res.ai_raw}</span></div>}{res.ai === false ? ' (The AI reader did not answer - printed numbers still work.)' : ''}{!res.ocr && res.ai == null ? ' (OCR is not installed on the server.)' : ''}</div>
        ) : (
          <div className="lens-list">
            {res.crop && <img className="lens-crop" src={`data:image/png;base64,${res.crop}`} alt="Captured area" title="The area you captured - compare the digits" />}
            {res.candidates.map(c => (
              <div className="lens-row" key={c.value}>
                <span className="mono lens-val">{c.value}</span>
                <span className={'lens-kind ' + c.kind.toLowerCase()}>{KIND_LABEL[c.kind]}</span>
                <span className="lens-src" title="OCR = printed text read by Tesseract, AI = read by the vision model">{c.sources.join(' + ')}</span>
                {c.sap.checked
                  ? c.sap.in_sap ? <span className="lens-sap ok">✓ in SAP{c.sap.plant_code ? ` · plant ${c.sap.plant_code}` : ''}</span> : <span className="lens-sap bad">✗ not in SAP</span>
                  : <span className="lens-sap" title={c.sap.note}>{c.sap.deferred ? 'SAP is checked when you press Confirm PO' : 'SAP not checked'}</span>}
                {writable && (target ? (
                  <span className="lens-act"><button className="btn sm primary" onClick={() => onApply(target, c.value)}>Use for {target} field</button></span>
                ) : (
                  <span className="lens-act">
                    <button className={'btn sm' + (c.kind === 'PO' || c.kind === 'SERVICE_PO' ? ' primary' : '')} onClick={() => onApply('PO', c.value)}>Use as PO</button>
                    <button className={'btn sm' + (c.kind === 'GRN' ? ' primary' : '')} onClick={() => onApply('GRN', c.value)}>Use as GRN</button>
                  </span>
                ))}
              </div>
            ))}
            {res.ai_raw && <div className="muted" style={{ fontSize: 11.5 }}>AI read: <span className="mono">{res.ai_raw}</span></div>}
            <div className="muted" style={{ fontSize: 11.5 }}>Check the digits against the picture, then press <b>Save</b> on the right. A value you apply is only a suggestion until you save.</div>
          </div>
        )}
    </div>
  )
}

function InvoicePages({ id, pages, writable, onApply, target, kick, clearTarget }: { id: number; pages: number; writable: boolean; onApply: (kind: 'PO' | 'GRN', v: string) => void; target: 'PO' | 'GRN' | null; kick: number; clearTarget: () => void }) {
  const [p, setP] = useState(1)
  const [src, setSrc] = useState('')
  const [err, setErr] = useState('')
  const [big, setBig] = useState(false)
  const [lensOn, setLensOn] = useState(false)
  useEffect(() => { if (kick > 0) { setLensOn(true); setRes(null); setLerr('') } }, [kick])      // the 🔍 button beside the PO / GRN field
  const [boxes, setBoxes] = useState<LensBox[]>([])
  const [res, setRes] = useState<LensResult | null>(null)
  const [busy, setBusy] = useState(false)
  const [lerr, setLerr] = useState('')
  const [ocrAvail, setOcrAvail] = useState(true)       // false when the server has no Tesseract: outlines then come from the AI on request
  const [detecting, setDetecting] = useState(false)
  const [detectMsg, setDetectMsg] = useState('')
  useEffect(() => {
    let url = ''
    setSrc(''); setErr(''); setRes(null); setLerr('')
    api.blobUrl(`/api/invoices/${id}/page/${p}.png?zoom=2.5`).then(u => { url = u; setSrc(u) }).catch(() => setErr('The original PDF is not available on the server.'))
    return () => { if (url) URL.revokeObjectURL(url) }
  }, [id, p])
  useEffect(() => {
    if (!lensOn) { setBoxes([]); return }
    let live = true
    setDetectMsg('')
    api.lensNumbers(id, p).then(r => { if (live) { setBoxes(r.boxes); setOcrAvail(r.available) } }).catch(() => { if (live) setBoxes([]) })
    return () => { live = false }
  }, [lensOn, id, p])
  const detectAi = async () => {
    setDetecting(true); setDetectMsg('')
    try {
      const r = await api.lensNumbers(id, p, true)
      setBoxes(r.boxes)
      setDetectMsg(r.boxes.length ? `${r.boxes.length} number(s) outlined - click one.` : 'The AI found no PO / GRN number on this page. Draw a box around it.')
    } catch (e) { setDetectMsg((e as Error).message || 'AI detection failed') } finally { setDetecting(false) }
  }
  const scan = async (body: Record<string, unknown>) => {
    setBusy(true); setLerr(''); setRes(null)
    try {
      const r = await api.lensScan(id, { page: p, ...(target ? { target } : {}), ...body })
      setRes(r)
      if (target && r.candidates.length) onApply(target, r.candidates[0].value)          // the number under the box goes straight into the field
    } catch (e) { setLerr((e as Error).message || 'Scan failed') } finally { setBusy(false) }
  }
  const lens: LensProps = {
    on: lensOn, boxes, busy,
    onToggle: () => { setLensOn(v => !v); setRes(null); setLerr(''); clearTarget() },
    onSelect: r => { void scan({ x: r.x, y: r.y, w: r.w, h: r.h }) },
    onBox: b => { void scan({ value: b.value, x: b.x, y: b.y, w: b.w, h: b.h }) },
  }
  return (
    <div style={{ display: 'flex', flexDirection: 'column', height: '100%', overflowY: 'auto' }}>
      {pages > 1 && (
        <div className="pagebar" style={{ flexShrink: 0 }}>
          <button className="btn sm" disabled={p <= 1} onClick={() => setP(p - 1)}>‹</button>
          <span>Page {p} of {pages}</span>
          <button className="btn sm" disabled={p >= pages} onClick={() => setP(p + 1)}>›</button>
        </div>
      )}
      {lensOn && <LensPanel target={target} res={res} busy={busy} err={lerr} writable={writable} onApply={onApply} onClose={() => { setLensOn(false); clearTarget() }}
        canDetect={!ocrAvail} detecting={detecting} onDetect={() => void detectAi()} detectMsg={detectMsg} />}
      {err ? <div className="empty">{err}</div> : src ? (
        <PanZoom src={src} alt={`Invoice page ${p}`} onFull={() => setBig(true)} lens={lens} />
      ) : <div className="empty"><span className="spin" /></div>}
      {big && <Viewer id={id} page={p} pages={pages} onClose={() => setBig(false)} onPage={setP} />}
    </div>
  )
}

const s = (v: unknown) => (v == null ? '' : String(v).trim())
function GrnCopy({ d }: { d: InvoiceDetail }) {
  const rows = d.compare.grn_rows
  if (!rows.length) return <div className="empty">No goods receipt found in SAP for this invoice.</div>
  const f = rows[0]
  return (
    <div className="paper">
      <div className="paper-h">
        <div className="co">Goods Receipt<small>FROM SAP · MSEG</small></div>
        <div className="dt"><small>GRN no.</small><span className="mono">{s(f.MBLNR)}</span><br /><small style={{ marginTop: 6 }}>Posted</small>{s(f.BUDAT_MKPF)}</div>
      </div>
      <div className="pmeta">
        <div><div className="k">Against PO</div><div className="val mono">{s(f.EBELN)}</div></div>
        <div><div className="k">Movement · plant</div><div className="val mono">{s(f.BWART)} · {s(f.WERKS)}</div></div>
      </div>
      <table className="ptable">
        <thead><tr><th>Item</th><th>Text</th><th className="r">Qty</th><th className="r">Value</th></tr></thead>
        <tbody>{rows.map((r, i) => (
          <tr key={i}><td className="mono">{s(r.EBELP)}</td><td>{s(r.SGTXT)}</td><td className="r">{s(r.MENGE)} {s(r.MEINS)}</td><td className="r">{inr(Number(r.DMBTR))}</td></tr>
        ))}</tbody>
      </table>
    </div>
  )
}
/** Find HSN value from a po_items row — EKPO.J_1BNBM only (new snapshots: HSNP_J_1BNBM) */
function poHsn(r: Record<string, unknown>): string {
  // New snapshots: SAP service adds HSNP_ prefix → HSNP_J_1BNBM
  if (r.HSNP_J_1BNBM) return String(r.HSNP_J_1BNBM)
  // Old snapshots: plain column name
  if (r.J_1BNBM) return String(r.J_1BNBM)
  return '—'
}

function PoCopy({ d }: { d: InvoiceDetail }) {
  const items = d.compare.po_items
  if (!items.length) return <div className="empty">PO not found in SAP.</div>
  return (
    <div className="paper">
      <div className="paper-h">
        <div className="co">Purchase Order<small>FROM SAP · EKKO / EKPO</small></div>
        <div className="dt"><small>PO no.</small><span className="mono">{d.po_number}</span><br /><small style={{ marginTop: 6 }}>PO date</small>{d.po_date || '—'}</div>
      </div>
      <div className="pmeta">
        <div><div className="k">Vendor</div><div className="val">{d.vendor}<br /><span className="mono">V-{d.vendor_code}</span></div></div>
        <div><div className="k">Company code · currency</div><div className="val mono">{d.company_code || '—'} · {d.currency}</div></div>
      </div>
      <table className="ptable">
        <thead><tr><th>Item</th><th>Description</th><th>HSN</th><th className="r">Qty</th><th className="r">Net value</th></tr></thead>
        <tbody>{items.map((r, i) => (
          <tr key={i}><td className="mono">{s(r.EBELP)}</td><td>{s(r.TXZ01)}</td><td className="mono">{poHsn(r)}</td><td className="r">{s(r.MENGE)} {s(r.MEINS)}</td><td className="r">{inr(Number(r.NETWR))}</td></tr>
        ))}</tbody>
      </table>
    </div>
  )
}

function LineItemsSection({ lines, invoiceHsn, writable, onSaved, invoiceId }: {
  lines: CompareLine[]; invoiceHsn: string | null; writable: boolean; onSaved: () => void; invoiceId: number
}) {
  const toast = useToast()
  const [editId, setEditId] = useState<number | null>(null)
  const [editVals, setEditVals] = useState<{ item: string; quantity: string; rate: string; amount: string; hsn_sac: string }>({ item: '', quantity: '', rate: '', amount: '', hsn_sac: '' })
  const [saving, setSaving] = useState(false)

  const startEdit = (l: CompareLine) => {
    setEditId(l.id)
    setEditVals({ item: l.item, quantity: String(l.quantity), rate: String(l.rate), amount: String(l.amount), hsn_sac: l.hsn_sac ?? '' })
  }
  const cancelEdit = () => setEditId(null)
  const [sameHsn, setSameHsn] = useState(true)        // edit row: HSN change also applies to the other lines that carry the same old HSN
  const [bulkHsn, setBulkHsn] = useState('')
  const sapHsn = (l: CompareLine) => (l.sap_item_hsn || '').split(',')[0].trim()
  /** HSN of one line or of many lines in ONE save (type it in the cell, or one click "Use SAP HSN") */
  const saveHsn = async (pairs: Array<[number, string]>, msg: string) => {
    const cur = new Map(lines.map(l => [l.id, l.hsn_sac ?? '']))
    const body: Record<string, unknown> = {}
    pairs.forEach(([id, v]) => { const x = v.trim(); if (x && x !== (cur.get(id) ?? '')) body[`line_${id}`] = { hsn_sac: x } })
    if (!Object.keys(body).length) { toast('Nothing to change', 'The HSN is already the same'); return }
    setSaving(true)
    try { await api.edit(invoiceId, body); toast('HSN updated', msg); onSaved() }
    catch (e) { toast('Save failed', (e as Error).message, true) } finally { setSaving(false) }
  }
  const saveEdit = async () => {
    if (editId == null) return
    setSaving(true)
    try {
      const body: Record<string, unknown> = { [`line_${editId}`]: editVals }
      const cur = lines.find(x => x.id === editId)
      const oldHsn = (cur?.hsn_sac ?? '').trim(), newHsn = editVals.hsn_sac.trim()
      if (sameHsn && newHsn && oldHsn && newHsn !== oldHsn)       // same HSN on several lines: ONE edit changes all of them
        lines.filter(x => x.id !== editId && (x.hsn_sac ?? '').trim() === oldHsn).forEach(x => { body[`line_${x.id}`] = { hsn_sac: newHsn } })
      await api.edit(invoiceId, body)
      toast('Line updated', Object.keys(body).length > 1 ? `Saved - HSN ${newHsn} also set on ${Object.keys(body).length - 1} other line(s)` : 'Changes saved')
      setEditId(null)
      onSaved()
    } catch (e) { toast('Save failed', (e as Error).message, true) } finally { setSaving(false) }
  }

  const hasSacService = lines.some(l => isSacServiceCode(l.hsn_sac)) || isSacServiceCode(invoiceHsn)
  return (
    <div className="msec">
      <div className="lbl"><span className="t">Line items</span><span className="h">Invoice / GRN</span></div>
      {hasSacService && (
        <div className="sac-warn">⚠️ SAC code starting 99 detected — this is a <b>service HSN</b>. Material invoices should have goods HSN (e.g. 7326xxxx). Please verify with vendor.</div>
      )}
      {writable && lines.length > 0 && (
        <div className="hsn-bulk" style={{ display: 'flex', gap: 6, alignItems: 'center', flexWrap: 'wrap', margin: '4px 0 8px', fontSize: 12 }}>
          <span className="muted">HSN:</span>
          <input className="line-edit mono" style={{ width: 110 }} placeholder="HSN for all lines" aria-label="HSN for all lines" value={bulkHsn}
            onChange={e => setBulkHsn(e.target.value.replace(/[^\d]/g, ''))}
            onKeyDown={e => { if (e.key === 'Enter' && bulkHsn) saveHsn(lines.map(l => [l.id, bulkHsn] as [number, string]), `All ${lines.length} lines: ${bulkHsn}`) }} />
          <button className="btn sm" disabled={saving || !bulkHsn} title="Set this HSN on every line"
            onClick={() => saveHsn(lines.map(l => [l.id, bulkHsn] as [number, string]), `All ${lines.length} lines: ${bulkHsn}`)}>Apply to all lines</button>
          {lines.some(l => sapHsn(l) && hsnDiffers(l.hsn_sac, l.sap_item_hsn)) && (
            <button className="btn sm primary" disabled={saving} title="Every line whose HSN differs gets the HSN of its SAP PO item"
              onClick={() => saveHsn(lines.filter(l => sapHsn(l) && hsnDiffers(l.hsn_sac, l.sap_item_hsn)).map(l => [l.id, sapHsn(l)] as [number, string]), 'Mismatching lines now use the SAP HSN')}>Use SAP HSN for mismatching lines</button>
          )}
        </div>
      )}
      <div style={{ overflowX: 'auto' }}>
        <table className="ltable">
          <thead><tr><th>Item</th><th>Invoice HSN</th><th>SAP HSN</th><th className="r">Qty</th><th className="r">GR qty</th><th className="r">Amount</th><th className="r">GR value</th><th /></tr></thead>
          <tbody>{lines.map(l => editId === l.id ? (
            <tr key={l.id} className="editing">
              <td><input className="line-edit" value={editVals.item} onChange={e => setEditVals(v => ({ ...v, item: e.target.value }))} /></td>
              <td>
                <input className="line-edit mono" style={{ width: 90 }} value={editVals.hsn_sac} onChange={e => setEditVals(v => ({ ...v, hsn_sac: e.target.value.replace(/[^\d]/g, '') }))} />
                {lines.filter(x => x.id !== l.id && (x.hsn_sac ?? '').trim() === (l.hsn_sac ?? '').trim() && (l.hsn_sac ?? '').trim()).length > 0 && (
                  <label style={{ display: 'block', fontSize: 11 }} title="The other lines with the same HSN get the new HSN too">
                    <input type="checkbox" checked={sameHsn} onChange={e => setSameHsn(e.target.checked)} /> all lines with HSN {l.hsn_sac}
                  </label>
                )}
              </td>
              <td className="mono lt-hsn">{l.sap_item_hsn || '—'}
                {sapHsn(l) && <button className="btn sm ghost" style={{ marginLeft: 6, padding: '0 6px' }} title="Copy the SAP HSN into the HSN field"
                  onClick={() => setEditVals(v => ({ ...v, hsn_sac: sapHsn(l) }))}>Use SAP</button>}</td>
              <td><input className="line-edit" style={{ width: 70, textAlign: 'right' }} value={editVals.quantity} title="Amount = quantity x rate is recalculated as you type"
                onChange={e => setEditVals(v => {
                  const q = parseFloat(e.target.value.replace(/,/g, '')), r = parseFloat(String(v.rate).replace(/,/g, ''))
                  return { ...v, quantity: e.target.value, amount: Number.isFinite(q) && Number.isFinite(r) && r > 0 ? String(Math.round(q * r * 100) / 100) : v.amount }
                })} /></td>
              <td style={{ textAlign: 'right' }}>{l.gr_quantity ?? '—'}</td>
              <td><input className="line-edit" style={{ width: 90, textAlign: 'right' }} value={editVals.amount} onChange={e => setEditVals(v => ({ ...v, amount: e.target.value }))} /></td>
              <td style={{ textAlign: 'right' }}>{l.gr_amount == null ? '—' : inr(l.gr_amount)}</td>
              <td style={{ display: 'flex', gap: 4 }}>
                <button className="btn sm primary" onClick={saveEdit} disabled={saving}>✓</button>
                <button className="btn sm" onClick={cancelEdit}>✕</button>
              </td>
            </tr>
          ) : (
            <tr key={l.id} className={(l.line_status !== 'OK' && l.line_status !== 'NA' ? 'bad' : '')}>
              <td title={l.item}>{l.item.slice(0, 32)}</td>
              <td className={'mono lt-hsn' + (hsnDiffers(l.hsn_sac, l.sap_item_hsn) ? ' hsn-diff' : '')}
                  title={hsnDiffers(l.hsn_sac, l.sap_item_hsn) ? `HSN MISMATCH - invoice ${l.hsn_sac} vs SAP ${l.sap_item_hsn}` : undefined}>
                {writable ? (
                  <input className="line-edit mono" style={{ width: 96 }} aria-label={`HSN of ${l.item.slice(0, 20)}`} defaultValue={l.hsn_sac ?? ''}
                    key={`${l.id}:${l.hsn_sac ?? ''}`} disabled={saving} title="Type the HSN and press Enter"
                    onBlur={e => { if (e.target.value.trim() !== (l.hsn_sac ?? '')) saveHsn([[l.id, e.target.value]], `Line HSN ${e.target.value.trim()}`) }}
                    onKeyDown={e => { if (e.key === 'Enter') (e.target as HTMLInputElement).blur() }} />
                ) : (l.hsn_sac || '—')}{isSacServiceCode(l.hsn_sac) && <span className="sac-badge">SVC</span>}
                {hsnDiffers(l.hsn_sac, l.sap_item_hsn) && <div className="hsn-pill">HSN mismatch<small>Invoice {l.hsn_sac} ≠ SAP {l.sap_item_hsn}</small>
                  {writable && sapHsn(l) && <button className="btn sm ghost" style={{ marginLeft: 6, padding: '0 6px' }} disabled={saving}
                    onClick={() => saveHsn([[l.id, sapHsn(l)]], `Line HSN ${sapHsn(l)} (SAP)`)}>Use SAP</button>}</div>}
              </td>
              <td className={'mono lt-hsn' + (hsnDiffers(l.hsn_sac, l.sap_item_hsn) ? ' hsn-diff' : '')}
                  title={l.sap_item_hsn ? `SAP PO line HSN: ${l.sap_item_hsn}` : 'SAP HSN not available'}>
                {l.sap_item_hsn || '—'}
              </td>
              <td style={{ textAlign: 'right' }}>{l.quantity}</td>
              <td style={{ textAlign: 'right' }}>{l.gr_quantity ?? '—'}</td>
              <td style={{ textAlign: 'right' }}>{inr(l.amount)}</td>
              <td style={{ textAlign: 'right' }}>{l.gr_amount == null ? '—' : inr(l.gr_amount)}</td>
              <td style={{ display: 'flex', gap: 4, alignItems: 'center' }}>
                {l.line_status === 'OK' ? <span className="mstat ok"><Icon d={ICONS.check} size={14} /></span> : l.line_status === 'NA' ? '' : <span className="tag review">{l.line_status}</span>}
                {writable && <button className="btn sm ghost" style={{ padding: '2px 7px' }} onClick={() => startEdit(l)} title="Edit line">✎</button>}
              </td>
            </tr>
          ))}</tbody>
        </table>
      </div>
    </div>
  )
}

function InvoiceDateRow({ editVal, dateRow, invoiceDate, writable, onChange }: {
  editVal: string | undefined; dateRow: CompareRow | undefined; invoiceDate: string | null; writable: boolean; onChange: (v: string) => void
}): JSX.Element {
  return (
    <div className="invoice-date-block" style={{ marginBottom: 10, padding: '8px 10px', background: '#f8f9fa', borderRadius: 6, border: '1px solid #e2e8f0' }}>
      <div style={{ fontSize: 11, fontWeight: 600, color: '#64748b', textTransform: 'uppercase', letterSpacing: '0.05em', marginBottom: 4 }}>Invoice Date</div>
      {writable ? (
        <input className={'cellbox' + (editVal !== undefined ? ' edited' : '')} aria-label="Invoice date"
          style={{ width: '100%' }}
          value={editVal ?? (dateRow?.invoice ?? invoiceDate ?? '')}
          onChange={e => onChange(e.target.value)} />
      ) : <div className="cellbox mono" style={{ width: '100%' }}>{(dateRow?.invoice ?? invoiceDate) || '—'}</div>}
    </div>
  )
}

export default function Recon() {
  const { id } = useParams()
  const nav = useNavigate()
  const loc = useLocation()
  const toast = useToast()
  const { can } = useAuth()
  const [d, setD] = useState<InvoiceDetail | null>(null)
  const [err, setErr] = useState('')
  const [tab, setTab] = useState<'inv' | 'grn' | 'po'>('inv')
  const [lensTarget, setLensTarget] = useState<'PO' | 'GRN' | null>(null)
  const [lensKick, setLensKick] = useState(0)
  const [edits, setEdits] = useState<Record<string, string>>({})
  const [reso, setReso] = useState('')
  const [note, setNote] = useState('')
  const [busy, setBusy] = useState(false)
  const [sapLooking, setSapLooking] = useState(false)
  const [sapResult, setSapResult] = useState<Record<string, unknown> | null>(null)
  const iid = Number(id)

  const load = useCallback(() => {
    api.invoice(iid).then(x => { setD(x); setErr(''); setReso(x.resolution ?? ''); setNote(x.resolution_note ?? '') }).catch(e => setErr(e.message))
  }, [iid])
  useEffect(() => { setEdits({}); load() }, [load])

  if (err) return <div className="err">{err}</div>
  if (!d) return <div className="empty"><span className="spin" /></div>

  const locked = d.miro_status === 'POSTED' || d.miro_status === 'PARKED'
  const writable: boolean = !!can('approver') && !locked
  const approve = RESOLUTIONS.find(r => r[0] === reso)?.[1] ?? false
  const open = d.issues.filter(i => i.severity === 'BLOCK' || i.severity === 'RECON')
  const confirmed = d.queue === 'MATCHED'

  /** send edits, then the resolution; returns the final queue */
  const save = async (): Promise<string | null> => {
    setBusy(true)
    try {
      let queue = d.queue
      if (Object.keys(edits).length) queue = (await api.edit(iid, edits)).queue as typeof d.queue
      if (reso && queue !== 'BLOCKED') queue = (await api.resolve(iid, { resolution: reso, note, approve_variance: approve })).queue as typeof d.queue
      setEdits({})
      load()
      return queue
    } catch (e) { toast('Could not save', (e as Error).message, true); return null } finally { setBusy(false) }
  }
  const onSapLookup = async () => {
    const po = edits.po_number ?? d.po_number ?? ''
    const grn = edits.grn_number ?? d.grn_number ?? ''
    if (!po && !grn) return toast('SAP lookup', 'Enter a PO or GRN number first', true)
    setSapLooking(true); setSapResult(null)
    try {
      const r = await api.post<Record<string, unknown>>(`/api/invoices/${iid}/sap-lookup`, { po_number: po, grn_number: grn })
      setSapResult(r)
      const ek = r.ekbe as { checked?: boolean; ok?: boolean; message?: string } | null | undefined
      if (r.subcontract && ek && ek.checked && !ek.ok) toast('EKBE check failed', ek.message || 'GRN failed the EKBE check', true)
      else if (r.grn_in_sap || r.po_in_sap) toast('SAP lookup', `Found in SAP — PO: ${r.po_number || '—'}  GRN: ${r.grn_number || '—'}`)
      else toast('SAP lookup', 'Not found in SAP', true)
    } catch (e) { toast('SAP lookup failed', (e as Error).message, true) } finally { setSapLooking(false) }
  }

  const onSave = async () => {
    const q = await save()
    if (q) toast('Changes saved', q === 'MATCHED' ? 'Everything now agrees with SAP' : `Invoice is in the ${q.toLowerCase()} queue`)
  }
  const onPush = async () => {
    // Push never saves: Save changes first, check that it is MATCHED, then Push
    if (d.queue !== 'MATCHED') return toast('Cannot push yet', 'Save first - only matched invoices go to SAP', true)
    try {
      const r = await api.push(iid)
      toast('Sent to MIRO robot', r.message)
      // done with this invoice: drop the edit focus and go back to the list it was opened from (fresh data, next invoice)
      setEdits({}); setReso(''); setNote('')
      if (document.activeElement instanceof HTMLElement) document.activeElement.blur()
      const from = (loc.state as { from?: string } | null)?.from ?? '/exceptions'
      nav(from, { replace: true, state: { refreshed: Date.now() } })
    } catch (e) { toast('Push failed', (e as Error).message, true) }
  }

  return (
    <section style={{ maxWidth: '100%', width: '100%' }}>
      <div className="recon-top">
        <button className="back" onClick={() => nav(-1)} aria-label="Back"><Icon d={ICONS.back} size={18} /></button>
        <div className="recon-title">
          <h1>Three-way reconciliation</h1>
          <p><span className="mono">{d.invoice_number || d.filename}</span> · {d.vendor}</p>
        </div>
        <span style={{ marginLeft: 'auto', marginTop: 4, display: 'flex', gap: 8 }}>
          <QueueTag q={d.queue} />{d.queue === 'MATCHED' && <MiroTag s={d.miro_status} />}
        </span>
      </div>

      <div className="refstrip">
        <div className="cell"><div className="k">Vendor</div><div className="v">{d.vendor}</div></div>
        <div className="cell"><div className="k">PO number</div><div className="v mono">{d.po_number || '—'}</div></div>
        <div className="cell"><div className="k">GRN number</div><div className="v mono">{d.grn_number || '—'}</div></div>
        <div className="cell"><div className="k">Invoice amount</div><div className="v num">{inr(d.total)}</div></div>
        <div className="cell"><div className="k">Plant</div><div className="v">{d.plant_code || '—'}{d.company_code ? ` · CC ${d.company_code}` : ''}</div></div>
      </div>

      {d.multi_po_flag && <div className="panel" style={{ padding: 12, marginBottom: 14, borderColor: '#9cc3ee', background: '#e3effc' }}>ⓘ Multi-PO invoice: {d.red_flag_reason}. {d.queue === 'MATCHED' ? 'PO, GRN and every line agree with SAP.' : 'Check the lines below.'}</div>}
      {d.final_status && <div className="final-status" title={d.final_status.reason}><b>Final status:</b> {d.final_status.label}{d.final_status.reason ? ` - ${d.final_status.reason.slice(0, 160)}` : ''}</div>}
      {d.miro_message && <div className={d.miro_status === 'FAILED' ? 'err' : 'panel'} style={{ padding: 12, marginBottom: 14 }}>Robot: {d.miro_message}{d.miro_doc_number ? ` (document ${d.miro_doc_number})` : ''}</div>}

      <div className="recon-grid">
        <div className="docwrap">
          <div className="doctabs">
            {([['inv', 'Digital Invoice'], ['grn', 'GRN Copy'], ['po', 'PO Copy']] as const).map(([k, l]) => (
              <button key={k} className={'doctab' + (tab === k ? ' on' : '')} onClick={() => setTab(k)}>{l}</button>
            ))}
          </div>
          <div className="docview">
            {tab === 'inv' && <InvoicePages id={iid} pages={d.page_count || 1} writable={writable} target={lensTarget} kick={lensKick} clearTarget={() => setLensTarget(null)} onApply={(kind, v) => {
              setEdits(e => ({ ...e, [kind === 'PO' ? 'po_number' : 'grn_number']: v }))
              toast(kind === 'PO' ? 'PO number set' : 'GRN number set', `${v} - check it, then press Save`)
            }} />}
            {tab === 'grn' && <GrnCopy d={d} />}
            {tab === 'po' && <PoCopy d={d} />}
          </div>
        </div>

        <div className="match">
          <div className="match-h"><b>Match details</b><span className="conf">{Math.round((d.confidence || 0) * 100)}% AI confidence</span></div>
          <div className="match-scroll">
          <div className="msec">
            <div className="lbl"><span className="t">Invoice vs SAP</span></div>

            {/* Invoice Date — label above field, separate from compare rows */}
            <InvoiceDateRow
              editVal={edits['invoice_date']}
              dateRow={d.compare.rows.find(r => r.field === 'invoice_date')}
              invoiceDate={d.invoice_date}
              writable={writable}
              onChange={v => setEdits({ ...edits, invoice_date: v })}
            />

            <div className="mrow hd"><span>Field</span><span>Invoice</span><span>GRN / SAP</span><span /></div>
            {d.compare.rows.filter(r => r.field !== 'invoice_date').map(r => {
              const grnState = r.field === 'grn_number' && r.note.startsWith('GRN_STATE:') ? r.note.slice(10) : ''
              const hsnBad = r.field === 'hsn_sac' && r.status === 'MISMATCH'
              return (
              <Fragment key={r.field}>
              <div className="mrow">
                <span className="field-k">{r.label}</span>
                {EDITABLE[r.field] && writable ? (
                  <div className="cellwrap">
                    <input className={'cellbox' + (edits[EDITABLE[r.field]] !== undefined ? ' edited' : '') + (grnState === 'BOTH' || grnState === 'INVOICE_ONLY' ? ' grn-filled' : grnState === 'SQL_FALLBACK' ? ' grn-sql' : '')} aria-label={r.label}
                      value={edits[EDITABLE[r.field]] ?? (r.field === 'gst_tax_code' ? (d.gst_tax_code ?? r.invoice) : r.invoice)}
                      placeholder={r.field === 'gst_tax_code' ? 'I3 or 9%' : undefined}
                      title={r.field === 'gst_tax_code' ? 'Type a tax code (I3) or the GST rate (9, 9%, 18%) - the code is picked from the GST master when you Save' : undefined}
                      onChange={e => setEdits({ ...edits, [EDITABLE[r.field]]: e.target.value })} />
                    {(r.field === 'po_number' || r.field === 'grn_number') && edits[EDITABLE[r.field]] !== undefined && (
                      <button type="button" className="btn sm cellscan" disabled={sapLooking}
                        title={`Search SAP SQL (EKBE / EKPO) for the ${r.field === 'po_number' ? 'PO' : 'GRN'} you typed, using the line items`}
                        onClick={() => onSapLookup()}>{sapLooking ? '…' : '🔍'}</button>
                    )}
                  </div>
                ) : r.field === 'hsn_sac' ? (
                  /* HSN: show single or multiple codes cleanly */
                  <div className={hsnBad ? 'hsn-bad-wrap' : ''}><HsnDisplay value={r.invoice} /></div>
                ) : <div className={'cellbox mono' + (grnState === 'BOTH' || grnState === 'INVOICE_ONLY' ? ' grn-filled' : grnState === 'SQL_FALLBACK' ? ' grn-sql' : '')}>{r.invoice || '—'}</div>}
                <div className={'cellbox po mono' + (hsnBad ? ' hsn-bad' : '') + (grnState === 'BOTH' || grnState === 'SQL_FALLBACK' ? ' grn-filled' : '')}
                     title={r.po ? `PO: ${r.po}` : ''}>{r.field === 'hsn_sac' ? r.po || '—' : r.grn || '—'}</div>
                <Stat s={r.status} />
              </div>
              {r.field === 'grn_number' && GRN_MSG[grnState] && <div className={'grn-msg ' + GRN_MSG[grnState][0]}>{GRN_MSG[grnState][1]}</div>}
              {r.field === 'hsn_sac' && isSub(d.po_number) && (
                <div className="muted" style={{ fontSize: 11, margin: '-2px 0 6px' }}>
                  Subcontract invoice (PO 83): default HSN <b className="mono">998898</b> is used - not compared with SAP.
                </div>
              )}
              {hsnBad && (
                <div className="hsn-alert">
                  <b>✕ HSN MISMATCH</b> - Invoice HSN <b className="mono">{r.invoice || '—'}</b> does not match SAP HSN
                  {r.grn ? <> (GRN <b className="mono">{r.grn}</b>)</> : null}
                  {r.po ? <> (PO <b className="mono">{r.po}</b>)</> : null}. Check the line items below - lines with a different HSN are marked with an "HSN mismatch" label.
                </div>
              )}
              </Fragment>
            )})}
            <div className="mrow">
              <span className="field-k">MIRO document type</span>
              {writable && d.doc_type_options.length > 1 ? (
                <select className={'cellbox' + (edits.doc_type !== undefined ? ' edited' : '')} aria-label="MIRO document type"
                  value={edits.doc_type ?? d.doc_type ?? ''} onChange={e => setEdits({ ...edits, doc_type: e.target.value })}>
                  <option value="">— choose —</option>
                  {d.doc_type_options.map(o => <option key={o.doc_type} value={o.doc_type}>{o.doc_type} · {o.description}</option>)}
                </select>
              ) : <div className="cellbox mono" title="From the document-type master of the plant">{d.doc_type ? `${d.doc_type} · ${d.doc_type_desc ?? ''}` : '—'}</div>}
              <div className="cellbox po mono">plant {d.plant_code || '—'}</div>
              <Stat s={d.doc_type ? 'OK' : 'MISSING'} />
            </div>
            <div className="muted" style={{ fontSize: 11.5, marginTop: 8 }}>{isSub(d.po_number)
              ? 'Subcontract invoice (PO 83): HSN is always the default 998898 (set in .env as SUBCONTRACT_DEFAULT_HSN) and is not compared with SAP.'
              : "HSN is read from the invoice only — the right-hand value is SAP's HSN, used just to compare."}</div>

            {/* SAP re-lookup button when PO or GRN is manually edited */}
            {(writable && (edits.po_number !== undefined || edits.grn_number !== undefined)) ? (
              <div style={{ marginTop: 10, display: 'flex', alignItems: 'center', gap: 10 }}>
                <button className="btn sm" onClick={onSapLookup} disabled={sapLooking}>
                  {sapLooking ? '…' : '🔍'} {isSub(edits.po_number ?? d.po_number) ? 'Confirm PO - check SAP (EKBE)' : 'Re-check SAP with entered PO/GRN'}
                </button>
                {sapResult != null ? (
                  <span style={{ fontSize: 12, color: (sapResult.po_in_sap || sapResult.grn_in_sap) ? '#16a34a' : '#dc2626' }}>
                    {(sapResult.po_in_sap || sapResult.grn_in_sap)
                      ? `✓ Found — PO: ${sapResult.po_number || '—'}  GRN: ${sapResult.grn_number || '—'}  Plant: ${sapResult.plant_code || '—'}`
                        + (sapResult.grn_amount ? `  GRN value: ${inr(Number(sapResult.grn_amount))}` : '')
                        + (sapResult.sap_hsn ? `  HSN: ${String(sapResult.sap_hsn)}` : '')
                        + (sapResult.sap_tax_code ? `  Tax code: ${String(sapResult.sap_tax_code)}` : '')
                      : '✗ Not found in SAP'}
                  </span>
                ) : null}
                {sapResult != null && sapResult.po_number && String(sapResult.po_number) !== String(edits.po_number ?? d.po_number ?? '') ? (
                  <button className="btn sm" onClick={() => setEdits({ ...edits, po_number: String(sapResult.po_number) })}>Use PO {String(sapResult.po_number)}</button>
                ) : null}
                {sapResult != null && sapResult.grn_number && String(sapResult.grn_number) !== String(edits.grn_number ?? d.grn_number ?? '') ? (
                  <button className="btn sm" onClick={() => setEdits({ ...edits, grn_number: String(sapResult.grn_number) })}>Use GRN {String(sapResult.grn_number)}</button>
                ) : null}
              </div>
            ) : null}
            {(sapResult != null && sapResult.subcontract) ? (() => {
              const ek = sapResult.ekbe as { checked?: boolean; ok?: boolean; message?: string } | null
              const bad = !ek || !ek.checked || !ek.ok
              return (
                <div style={{ marginTop: 8, padding: '8px 10px', borderRadius: 6, fontSize: 12,
                  background: bad ? '#fef2f2' : '#f0fdf4', border: '1px solid ' + (bad ? '#fecaca' : '#bbf7d0') }}>
                  <b>Subcontract GRN check (EKBE)</b><br />
                  {ek && ek.message ? ek.message : 'EKBE could not be read - the invoice will not be posted until it is checked.'}
                </div>
              )
            })() : null}
            {(sapResult != null && (sapResult.po_in_sap || sapResult.grn_in_sap)) ? (
              <div style={{ marginTop: 8, padding: '8px 10px', background: '#f0fdf4', borderRadius: 6, border: '1px solid #bbf7d0', fontSize: 12 }}>
                <b>SAP matched details</b><br />
                PO date: {String(sapResult.po_date || '—')} · GRN date: {String(sapResult.grn_date || '—')} · GRN amount: {sapResult.grn_amount ? `₹${Number(sapResult.grn_amount).toLocaleString('en-IN', { maximumFractionDigits: 2 })}` : '—'}<br />
                Vendor code: {String(sapResult.sap_vendor_code || sapResult.vendor_code || '—')} · Plant: {String(sapResult.plant_code || '—')} · Tax code: {String(sapResult.sap_tax_code || '—')} · Company: {String(sapResult.company_code || '—')}
              </div>
            ) : null}
          </div>

          {open.length > 0 && (
            <div className="msec">
              <div className="lbl"><span className="t">Open issues ({open.length})</span></div>
              <div className="issues" style={{ padding: 0 }}>
                {open.map((i, k) => (
                  <div className="iss" key={k}>
                    <span className={'tag sev ' + (i.severity === 'BLOCK' ? 'blocked' : 'review')}>{i.severity === 'BLOCK' ? 'Blocked' : 'Mismatch'}</span>
                    <span>{i.message}</span>
                  </div>
                ))}
              </div>
            </div>
          )}

          <LineItemsSection lines={d.compare.lines} invoiceHsn={d.hsn_sac} writable={writable} onSaved={load} invoiceId={iid} />

          <div className={'variance-bar ' + (d.variance_amount ? 'nonzero' : 'zero')}>
            <span className="lft">{d.variance_amount ? 'Amount variance' : 'No amount variance'}</span>
            <span className="num">{inr(d.variance_amount ?? 0)}</span>
          </div>

          <div className="reso">
            <div className="t">Resolution</div>
            <select value={reso} onChange={e => setReso(e.target.value)} disabled={!writable || d.queue === 'BLOCKED'} aria-label="Resolution">
              <option value="">{d.queue === 'BLOCKED' ? 'Correct the missing data first…' : 'Select a resolution…'}</option>
              {RESOLUTIONS.map(([l]) => <option key={l}>{l}</option>)}
            </select>
            <textarea rows={2} placeholder="Add a note for the audit trail…" value={note} onChange={e => setNote(e.target.value)} disabled={!writable} aria-label="Note" />
            {d.resolved_by && <div className="muted" style={{ fontSize: 12, marginTop: 6 }}>Last resolved by {d.resolved_by} · {dt(d.resolved_at)}</div>}
            <div className="acts">
              <button className="btn" onClick={onSave} disabled={!writable || busy || (!Object.keys(edits).length && !reso)}>Save changes</button>
              <button className="btn primary lg" onClick={onPush} disabled={!writable || busy || !confirmed || !!Object.keys(edits).length} data-testid="push">
                Push to SAP MIRO<Icon d={ICONS.arrow} size={15} />
              </button>
            </div>
            {locked && <div className="muted" style={{ marginTop: 8 }}>Already {d.miro_status?.toLowerCase()} in SAP — read only.</div>}
            {!can('approver') && <div className="muted" style={{ marginTop: 8 }}>View-only access.</div>}
          </div>

          <div className="msec">
            <div className="lbl"><span className="t">History</span></div>
            <div className="hist">{d.history.slice(0, 8).map((h, i) => <div key={i}><b>{h.action}</b> · {h.actor || 'system'} · {dt(h.at)}</div>)}</div>
          </div>
          </div>{/* end match-scroll */}
        </div>
      </div>
    </section>
  )
}
