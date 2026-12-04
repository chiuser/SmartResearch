import * as sdk from '@hermes/plugin-sdk'
import { createElement as h, useEffect, useRef, useState } from 'react'

const pagePath = '/skill-release-review'
const title = 'Skill 补丁审批'
const refreshInterval = 30_000
const confirmationTimeout = 60_000
const statusText = {
  proposed: '待批准验证', historical: '历史验证中', future: '等待或验证新样本',
  awaiting_release: '待批准发布', approved: '等待发布', publishing: '发布中',
  published: '已发布', rejected: '已拒绝', failed: '验证失败', expired: '验证过期',
  stale: '基线已变更', pending: '证据不足或待执行', pass: '通过', fail: '失败',
  inconclusive: '证据不足', native_waiting: '等待导入', native_blocked: '原始提案待处理',
  native_imported: '已转为正式提案', native_unreadable: '原始提案无法读取', native_rejected: '原始提案已退回',
}
const labels = { baseline: '正式版', candidate: '候选版' }
const surface = {
  border: '1px solid var(--ui-border)', borderRadius: 8, padding: '12px 14px',
  background: 'var(--ui-bg-surface)', minWidth: 0,
}
const muted = { color: 'var(--ui-text-secondary)', margin: '4px 0' }

function showTime(value) {
  if (!value) return ''
  return new Date(typeof value === 'number' ? value * 1000 : value).toLocaleString('zh-CN', { dateStyle: 'medium', timeStyle: 'short' })
}

function status(name) {
  return statusText[name] ?? name
}

function action(label, onClick, { disabled = false, primary = false } = {}) {
  return h('button', {
    type: 'button', onClick, disabled,
    style: {
      border: '1px solid var(--ui-border)', borderRadius: 6, padding: '7px 12px',
      cursor: disabled ? 'default' : 'pointer', opacity: disabled ? .6 : 1,
      background: primary ? 'var(--ui-accent)' : 'var(--ui-bg-surface)',
      color: primary ? 'var(--ui-accent-contrast, white)' : 'var(--ui-text-primary)',
      fontWeight: primary ? 600 : 400,
    },
  }, label)
}

function jsonPreview(value) {
  return h('pre', { style: { overflow: 'auto', whiteSpace: 'pre-wrap', overflowWrap: 'anywhere',
    margin: '8px 0', fontSize: 12, maxHeight: '28em' } }, JSON.stringify(value, null, 2))
}

function Diff({ patch }) {
  return h('pre', { tabIndex: 0, 'aria-label': '补丁差异',
    style: { overflow: 'auto', maxHeight: '33em', margin: 0, padding: '8px 0',
      fontSize: 12, lineHeight: 1.55, background: 'var(--ui-bg)', borderRadius: 6 } },
  patch.trimEnd().split('\n').map((line, index) => {
    const addition = line.startsWith('+') && !line.startsWith('+++')
    const deletion = line.startsWith('-') && !line.startsWith('---')
    const background = addition ? 'rgba(39, 153, 92, .17)' : deletion ? 'rgba(205, 61, 61, .14)' : 'transparent'
    return h('span', { key: index, style: { display: 'block', width: 'max-content',
      minWidth: '100%', padding: '0 8px', background } }, line || ' ')
  }))
}

function Case({ entry }) {
  return h('details', { style: { padding: '9px 0', borderTop: '1px solid var(--ui-border)' } },
    h('summary', { style: { cursor: 'pointer', fontWeight: 500 } },
      `${entry.phase === 'historical' ? '历史' : '未来'} · ${entry.id} · ${status(entry.status)}`),
    entry.evaluated_at && h('p', { style: muted }, showTime(entry.evaluated_at)),
    ['baseline', 'candidate'].map(arm => {
      const evidence = entry.result[arm]
      return evidence && h('p', { key: arm, style: { ...muted, overflowWrap: 'anywhere' } },
        labels[arm], ' ', h('code', { title: evidence.revision }, evidence.revision.slice(0, 12)),
        ' · ', evidence.evidence)
    }),
    (entry.result.checks ?? []).map(check => h('p', { key: check.id, style: muted },
      check.id, ' · ', status(check.status), ' · ', check.evidence)),
    Object.entries(entry.evidence).map(([name, body]) =>
      h('details', { key: name }, h('summary', null, '查看两版结果与事实输入'), jsonPreview(body))),
  )
}

function Proposal({ item, ready, busy, submit }) {
  const plan = item.plan
  const review = item.review
  const button = review?.stage === 'candidate' ? '同意进入验证' : '批准发布'
  return h('article', { style: { display: 'grid', gap: 12, minWidth: 0, alignContent: 'start' } },
    h('section', { style: surface },
      h('h2', { style: { fontSize: 20, margin: '0 0 5px', overflowWrap: 'anywhere' } }, item.skill),
      h('p', { style: muted }, status(item.status), ' · ', showTime(item.proposed_at)),
      h('p', { style: { margin: '10px 0', whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' } }, item.reason),
      h('p', { style: muted }, '正式版 ', h('code', { title: item.base }, item.base.slice(0, 12)),
        '　候选版 ', h('code', { title: item.candidate }, item.candidate.slice(0, 12))),
      item.native_sources?.length > 0 && h('p', { style: muted }, 'Hermes 原生提案 ', item.native_sources.join('、')),
      item.receipt && h('p', { style: muted }, 'Git 已发布 ', showTime(item.receipt.published_at)),
    ),
    h('section', { style: surface },
      h('h3', { style: { margin: '0 0 8px', fontSize: 15 } }, '验证'),
      h('p', { style: muted }, '历史样本 ', plan.historical.join('、'),
        '。未来样本需通过 ', plan.future_minimum, ' 个。'),
      item.deadline
        ? h('p', { style: muted }, '验证截止 ', showTime(item.deadline))
        : h('p', { style: muted }, '批准后验证窗口 ', plan.future_window_seconds / 3600, ' 小时'),
      item.cases.map(entry => h(Case, { key: `${entry.phase}:${entry.id}`, entry })),
    ),
    h('section', { style: surface },
      h('h3', { style: { margin: '0 0 8px', fontSize: 15 } }, '补丁差异'),
      h(Diff, { patch: item.patch }),
    ),
    review && h('section', {
      style: { ...surface, position: 'sticky', bottom: 0, display: 'flex', flexWrap: 'wrap',
        justifyContent: 'space-between', alignItems: 'center', gap: 8 },
    },
    h('span', { style: muted }, review.stage === 'candidate' ? '批准后由程序开始验证。' : '批准后由程序发布此版本。'),
    h('div', { style: { display: 'flex', gap: 8, flexWrap: 'wrap' } },
      action('拒绝', () => submit('reject'), { disabled: busy || !ready }),
      action(busy ? '等待系统确认…' : button, () => submit('approve'), { primary: true, disabled: busy || !ready }))),
  )
}


function NativeWrite({ item, busy, reject }) {
  const [confirm, setConfirm] = useState(false)
  return h('article', { style: { display: 'grid', gap: 12, minWidth: 0 } },
    h('section', { style: surface },
      h('h2', { style: { fontSize: 20, margin: '0 0 5px' } }, 'Hermes 原始提案 ', item.id),
      h('p', { style: muted }, status(item.status), ' · ', showTime(item.proposed_at)),
      h('p', { style: { overflowWrap: 'anywhere' } }, item.summary),
      item.reason && h('p', { role: 'status' }, item.reason),
      item.proposal && h('p', { style: muted }, '正式提案 ', item.proposal)),
    item.patch && h('section', { style: surface }, h('h3', null, '待导入差异'), h(Diff, { patch: item.patch })),
    item.payload && h('section', { style: surface },
      h('h3', { style: { margin: '0 0 8px', fontSize: 15 } }, '原始操作'),
      jsonPreview(item.payload)),
    item.status !== 'native_imported' && item.fingerprint && h('section', { style: surface },
      confirm
        ? h('div', { style: { display: 'flex', flexWrap: 'wrap', gap: 8, alignItems: 'center' } },
            h('span', { style: muted }, '退回后会保留原始记录。'),
            action('取消', () => setConfirm(false), { disabled: busy }),
            action('确认退回', reject, { primary: true, disabled: busy }))
        : action('退回原始提案', () => setConfirm(true), { disabled: busy })),
  )
}

function ReviewPage({ rest }) {
  const profile = sdk.useValue(sdk.host.state.profile)
  const socket = sdk.useValue(sdk.host.state.gateway)
  return h(ReviewScreen, { key: profile + ':' + socket, profile, rest, connected: socket === 'open' })
}

function ReviewScreen({ profile, connected, rest }) {
  const [queue, setQueue] = useState(null)
  const [selected, select] = useState(null)
  const [entry, setEntry] = useState(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [refresh, setRefresh] = useState(0)
  const acting = useRef(false)
  const epoch = () => sdk.gatewayActivationEpoch?.()

  useEffect(() => {
    if (!connected) return
    let active = true
    let inFlight = false
    async function load() {
      if (!active || inFlight || acting.current) return
      const route = epoch()
      inFlight = true
      try {
        const current = await rest('/queue')
        if (current.error) throw new Error(current.error)
        if (!active || route !== epoch()) return
        setQueue(current)
        const nativeWrites = current.native_writes ?? []
        const items = [...current.proposals, ...nativeWrites]
        const id = items.some(item => item.id === selected) ? selected : items[0]?.id ?? null
        if (id !== selected) {
          select(id)
          setEntry(null)
        } else if (id) {
          const nativeItem = nativeWrites.find(item => item.id === id)
          const endpoint = nativeItem ? '/native/' : '/proposal/'
          const detail = nativeItem?.status === 'native_unreadable' ? nativeItem
            : await rest(endpoint + encodeURIComponent(id) + '?scope=' + encodeURIComponent(current.scope))
          if (detail.error) throw new Error(detail.error)
          if (active && route === epoch()) setEntry({ ...detail, native: Boolean(nativeItem) })
        }
      } catch (err) {
        if (active && route === epoch()) setError(String(err.message ?? err))
      } finally {
        inFlight = false
      }
    }
    load()
    const interval = setInterval(load, refreshInterval)
    return () => { active = false; clearInterval(interval) }
  }, [connected, selected, refresh, rest])

  async function operate(method, decision) {
    if (!queue || acting.current) return
    const route = epoch()
    acting.current = true
    setBusy(true)
    setError('')
    setNotice('')
    try {
      const args = { scope: queue.scope }
      if (method === 'decide') Object.assign(args, {
        proposal: entry.id, stage: entry.review.stage, decision, reviewed: entry.review.options[decision],
      })
      if (method === 'native/reject') Object.assign(args, {
        id: entry.id, fingerprint: entry.fingerprint,
      })
      const result = await rest('/' + method, { method: 'POST', body: args, timeoutMs: confirmationTimeout })
      if (result.error) throw new Error(result.error)
      if (route !== epoch()) return
      setNotice(method === 'enroll' ? '本机签名已绑定。' : status(result.status) + '。')
      if (method !== 'enroll') setEntry(null)
    } catch (err) {
      if (route === epoch()) setError(String(err.message ?? err))
    } finally {
      acting.current = false
      setBusy(false)
      setRefresh(value => value + 1)
    }
  }

  const entries = [...(queue?.proposals ?? []), ...(queue?.native_writes ?? [])]
  const ready = queue?.key_state === 'ready'
  const keyMessages = {
    unbound: '首次使用需绑定本机签名身份。之后每次审批只需确认系统提示。',
    external: '此 Profile 已登记其他签名身份，请沿用已有审批方式。',
    unavailable: '当前后端无法使用本机 Secure Enclave 签名。',
  }
  return h('main', { style: { height: '100%', overflow: 'auto', color: 'var(--ui-text-primary)',
    background: 'var(--ui-bg)', padding: '16px clamp(10px, 2vw, 28px)', fontSize: 13 } },
  h('header', { style: { display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 10,
    marginBottom: 12 } },
    h('div', null, h('h1', { style: { fontSize: 23, margin: 0 } }, title),
      h('p', { style: muted }, profile)),
    action('刷新', () => { setError(''); setRefresh(value => value + 1) }, { disabled: busy || !connected })),
  !connected && h('p', { role: 'status', style: surface }, '正在等待 Hermes 连接。'),
  error && h('p', { role: 'alert', style: surface }, error),
  notice && h('p', { role: 'status', style: surface }, notice),
  queue && !ready && h('div', { style: { ...surface, display: 'flex', flexWrap: 'wrap',
    alignItems: 'center', justifyContent: 'space-between', gap: 8, marginBottom: 12 } },
    h('span', null, keyMessages[queue.key_state]),
    queue.key_state === 'unbound' && action(busy ? '等待系统确认…' : '绑定本机签名',
      () => operate('enroll'), { primary: true, disabled: busy })),
  queue && !entries.length && h('p', { style: surface }, '暂无 Skill 补丁提案。'),
  entries.length > 0 && h('div', { style: {
    display: 'flex', gap: 12, alignItems: 'start', flexWrap: 'wrap',
  } },
    h('nav', { 'aria-label': '补丁提案', style: { ...surface, flex: '1 1 175px', maxWidth: 320, padding: 4 } },
      entries.map(item => h('button', {
        key: item.id, type: 'button', disabled: busy, 'aria-current': item.id === selected ? 'true' : undefined,
        onClick: () => { if (item.id !== selected) { setEntry(null); select(item.id) }; setError(''); setNotice('') },
        style: { display: 'block', width: '100%', textAlign: 'left', padding: '8px 10px',
          border: 0, borderRadius: 4, cursor: 'pointer', color: 'inherit', overflowWrap: 'anywhere',
          background: item.id === selected ? 'var(--ui-bg-hover)' : 'transparent' },
      }, h('strong', null, item.id.length === 8 ? 'Hermes ' + item.id : item.skill),
      h('div', { style: muted }, status(item.status), ' · ', showTime(item.proposed_at))))),
    h('div', { style: { flex: '4 1 450px', minWidth: 0 } },
      entry?.id === selected && (entry?.native
        ? h(NativeWrite, { key: entry.id, item: entry, busy, reject: () => operate('native/reject') })
        : entry && h(Proposal, { item: entry, ready, busy, submit: decision => operate('decide', decision) })))),
  )
}

export default {
  id: 'skill-release-review',
  name: title,
  register(ctx) {
    ctx.register({
      id: 'review', area: 'routes', data: { path: pagePath }, render: () => h(ReviewPage, { rest: ctx.rest }),
    })
    ctx.register({
      id: 'nav', area: 'sidebar.nav',
      data: { path: pagePath, label: title, codicon: 'git-pull-request' },
    })
  },
}
