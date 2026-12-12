import { atom, read, update } from 'claude-code'
import type { Register, EngineInterface } from 'claude-code'

import type { Snapshot, SlotLive } from '../types'

// The llama.cpp server to watch; set by the `serverUrl` option (see plugin.json).
const DEFAULT_SERVER = 'http://127.0.0.1:8080'
let SERVER = DEFAULT_SERVER
const POLL_MS = 1000
// Keep showing the last request's numbers this long after it finishes.
const LINGER_MS = 30_000
const PANE = 'qwen-tokens'

const snap = atom({ plugin: 'qwen-tokens', key: 'snap' } as const, null, {
  shape: 'snap-1',
})
const isBandHidden = atom(
  { plugin: 'qwen-tokens', key: 'isBandHidden' } as const,
  false,
)

type RawSlot = {
  id: number
  n_ctx: number
  is_processing: boolean
  id_task: number
  n_prompt_tokens?: number
  n_prompt_tokens_processed?: number
  n_prompt_tokens_cache?: number
  next_token?: { n_decoded?: number }[]
}

type Prev = { task: number; decoded: number; promptDone: number; at: number }

const k = (n: number): string =>
  n >= 10_000 ? `${(n / 1000).toFixed(0)}k` : n >= 1000 ? `${(n / 1000).toFixed(1)}k` : `${n}`

const ctxUsed = (s: SlotLive): number => s.promptTotal + s.decoded

/** One line describing a slot, e.g. "prompt 29.2k/31.3k (850 t/s) · out 412 (38 t/s) · ctx 31.7k/131k". */
const describe = (s: SlotLive): string => {
  const parts: string[] = []
  const reading = s.isProcessing && s.promptDone < s.promptTotal
  parts.push(
    reading
      ? `reading ${k(s.promptDone)}/${k(s.promptTotal)}` +
          (s.promptRate > 0 ? ` (${Math.round(s.promptRate)} t/s)` : '')
      : `prompt ${k(s.promptTotal)}`,
  )
  parts.push(
    `out ${k(s.decoded)}` +
      (s.isProcessing && s.outRate > 0 ? ` (${s.outRate.toFixed(1)} t/s)` : ''),
  )
  const used = ctxUsed(s)
  parts.push(`ctx ${k(used)}/${k(s.ctx)} (${Math.round((used / s.ctx) * 100)}%)`)
  return parts.join(' · ')
}

/** Slots worth showing: busy ones, else the most recently finished within LINGER_MS. */
const visible = (value: Snapshot | null, now: number, lastActive: number): SlotLive[] => {
  if (value === null || !value.isUp) return []
  const busy = value.slots.filter(s => s.isProcessing)
  if (busy.length > 0) return busy
  if (now - lastActive > LINGER_MS) return []
  return value.slots.filter(s => s.promptTotal > 0 || s.decoded > 0).slice(0, 1)
}

const prev = new Map<number, Prev>()
let lastActive = 0
let isPolling = false

async function poll($: EngineInterface): Promise<void> {
  if (isPolling) return
  isPolling = true
  try {
    const now = await $.clock.now()
    let next: Snapshot
    try {
      const res = await $.http.fetch(`${SERVER}/slots`, { timeoutMs: 2500 })
      if (!res.ok) throw new Error(`HTTP ${res.status}`)
      const raw = JSON.parse(res.text) as RawSlot[]
      const slots: SlotLive[] = raw.map(r => {
        const decoded = r.next_token?.[0]?.n_decoded ?? 0
        const promptDone = r.n_prompt_tokens_processed ?? 0
        const before = prev.get(r.id)
        const sameTask = before !== undefined && before.task === r.id_task
        const dt = sameTask ? (now - before.at) / 1000 : 0
        const outRate = sameTask && dt > 0 ? Math.max(0, (decoded - before.decoded) / dt) : 0
        const promptRate =
          sameTask && dt > 0 ? Math.max(0, (promptDone - before.promptDone) / dt) : 0
        prev.set(r.id, { task: r.id_task, decoded, promptDone, at: now })
        return {
          id: r.id,
          isProcessing: r.is_processing,
          ctx: r.n_ctx,
          promptTotal: r.n_prompt_tokens ?? 0,
          promptDone,
          decoded,
          outRate,
          promptRate,
        }
      })
      if (slots.some(s => s.isProcessing)) lastActive = now
      next = { isUp: true, error: null, at: now, slots }
    } catch (err) {
      next = {
        isUp: false,
        error: err instanceof Error ? err.message : String(err),
        at: now,
        slots: [],
      }
    }
    await update($, snap, () => next)

    const shown = visible(next, now, lastActive)
    const busy = shown.find(s => s.isProcessing)
    $.ui.status(busy ? `Qwen ${describe(busy)}` : undefined)
  } finally {
    isPolling = false
  }
}

export const register: Register = (on, options) => {
  const url = typeof options.serverUrl === 'string' ? options.serverUrl.trim() : ''
  SERVER = (url.length > 0 ? url : DEFAULT_SERVER).replace(/\/+$/, '')
  on('session.start', async ($, e, next) => {
    await $.command.register({
      name: 'qwen-tokens',
      description: 'Open the live Qwen token counter pane (and show the band again)',
    })
    $.clock.every(POLL_MS, () => {
      void poll($)
    })
    return next(e)
  })

  on('command.run', { command: 'qwen-tokens' }, async $ => {
    await update($, isBandHidden, () => false)
    const { isPlaced } = await $.ui.open({ id: PANE, title: 'Qwen tokens' })
    return {
      text: isPlaced
        ? 'Qwen token pane opened.'
        : 'This app does not place panes; the live counter shows above the prompt and in the status line while Qwen works.',
    }
  })

  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    const value = await read($, snap)
    const now = await $.clock.now()
    const shown = visible(value, now, lastActive)
    if (e.props.hasSurvey || shown.length === 0 || (await read($, isBandHidden))) {
      return next(e)
    }
    const { Box, Button, Text } = $.ui.resolve(e)
    return (
      <Box flexDirection="column">
        {shown.map(s => (
          <Box>
            <Text color={s.isProcessing ? 'green' : undefined} dimColor={!s.isProcessing}>
              {s.isProcessing ? '● ' : '○ '}Qwen{shown.length > 1 ? ` #${s.id}` : ''}:{' '}
            </Text>
            <Text dimColor={!s.isProcessing}>{describe(s)} </Text>
          </Box>
        ))}
        <Button key="hide" label="Hide" onPress={() => update($, isBandHidden, () => true)} />
      </Box>
    )
  })

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const { Box, Text } = $.ui.resolve(e)
    const value = await read($, snap)
    if (value === null) return <Text dimColor>Waiting for the first reading…</Text>
    if (!value.isUp) {
      return (
        <Box flexDirection="column">
          <Text color="red">llama-server not reachable at {SERVER}</Text>
          <Text dimColor>{value.error ?? ''}</Text>
        </Box>
      )
    }
    return (
      <Box flexDirection="column">
        {value.slots.map(s => (
          <Box flexDirection="column" marginBottom={1}>
            <Text bold color={s.isProcessing ? 'green' : undefined}>
              Slot {s.id} {s.isProcessing ? '— working' : '— idle'}
            </Text>
            <Text>
              Prompt read: {s.promptDone.toLocaleString()} / {s.promptTotal.toLocaleString()}
              {s.isProcessing && s.promptRate > 0 ? `  (${Math.round(s.promptRate)} t/s)` : ''}
            </Text>
            <Text>
              Output: {s.decoded.toLocaleString()}
              {s.isProcessing && s.outRate > 0 ? `  (${s.outRate.toFixed(1)} t/s)` : ''}
            </Text>
            <Text>
              Context: {ctxUsed(s).toLocaleString()} / {s.ctx.toLocaleString()} (
              {Math.round((ctxUsed(s) / s.ctx) * 100)}%)
            </Text>
          </Box>
        ))}
        <Text dimColor>Live from {SERVER}/slots, every {POLL_MS / 1000}s</Text>
      </Box>
    )
  })

}
