/**
 * Build the example flange (base disc + hub + centre bore + six bolt holes)
 * entirely through dsh-brep's public tool functions.
 *
 * Run: node examples/build-flange.mjs
 */
import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { executeBrep, render } from '../lib/tool.js'

const here = path.dirname(fileURLToPath(import.meta.url))
const stateDir = mkdtempSync(path.join(tmpdir(), 'dsh-brep-flange-state-'))
const exec = { agent: { session: { id: 'flange-example', header: { cwd: here } } }, signal: new AbortController().signal }
const transcript = []

async function call(op, args) {
  const value = await executeBrep({ op, args }, exec, { stateDir, cwd: here })
  const text = render(null, value).map((block) => block.text).join('\n')
  transcript.push({ op, args, ok: value.ok, text })
  console.log(`${value.ok ? '✓' : '✗'} ${text.split('\n')[0]}`)
  if (!value.ok) throw new Error(text)
  return value
}

try {
  await call('primitive', { kind: 'cylinder', size: [24, 6] }) // s1 base disc
  await call('primitive', { kind: 'cylinder', size: [11, 16] }) // s2 hub
  await call('transform', { shape: 's2', translate: [0, 0, 2] }) // s3 hub shifted up
  await call('boolean', { a: 's1', b: 's3', kind: 'fuse' }) // s4

  await call('primitive', { kind: 'cylinder', size: [7, 30] }) // s5 bore cutter
  await call('transform', { shape: 's5', translate: [0, 0, -5] }) // s6
  await call('boolean', { a: 's4', b: 's6', kind: 'cut' }) // s7

  let current = 's7'
  const boltCount = 6
  const boltRadius = 16.5
  const holeRadius = 2.4
  for (let i = 0; i < boltCount; i += 1) {
    const angle = (2 * Math.PI * i) / boltCount
    const x = boltRadius * Math.cos(angle)
    const y = boltRadius * Math.sin(angle)
    const hole = await call('primitive', { kind: 'cylinder', size: [holeRadius, 20] })
    const moved = await call('transform', { shape: hole.shape, translate: [x, y, -5] })
    const cut = await call('boolean', { a: current, b: moved.shape, kind: 'cut' })
    current = cut.shape
  }
  console.log(`\nfinal: ${current}`)

  const inspected = await call('inspect', { shape: current, detail: 'summary' })
  await call('export', { shape: current, path: path.join(here, 'flange.step') })
  await call('export', { shape: current, path: path.join(here, 'flange.brep') })
  await call('export', { shape: current, path: path.join(here, 'flange.stl') })

  console.log(`\ncounts: ${JSON.stringify(inspected.counts)}`)
  console.log(`volume: ${inspected.volume}, area: ${inspected.area}`)
} finally {
  rmSync(stateDir, { recursive: true, force: true })
}
