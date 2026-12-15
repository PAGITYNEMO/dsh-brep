import test, { after } from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, mkdirSync, rmSync, existsSync, readFileSync, writeFileSync, statSync } from 'node:fs'
import { tmpdir } from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

import { createBrepTool, executeBrep, render } from '../lib/tool.js'

const root = mkdtempSync(path.join(tmpdir(), 'dsh-brep-test-'))
let sessionCounter = 0

after(() => rmSync(root, { recursive: true, force: true }))

const here = path.dirname(fileURLToPath(import.meta.url))
const FLANGE = path.join(here, '..', 'examples', 'flange.step')
const OVERLAP = path.join(here, 'fixtures', 'overlap-two.step')

// A real but empty OCCT compound (BRepTools.Write_s of TopoDS_Compound()).
// 0.1.0 could store shapes like this (disjoint intersect); 0.2.0 must refuse them.
const EMPTY_BREP = 'DBRep_DrawableShape\n\nCASCADE Topology V3, (c) Open Cascade\nLocations 0\nCurve2ds 0\nCurves 0\nPolygon3D 0\nPolygonOnTriangulations 0\nSurfaces 0\nTriangulations 0\n\nTShapes 1\nCo\n\n1100000\n*\n\n+1 0 '

function newSession() {
  sessionCounter += 1
  const stateDir = path.join(root, `state-${sessionCounter}`)
  const cwd = path.join(root, `cwd-${sessionCounter}`)
  mkdirSync(cwd, { recursive: true })
  const exec = {
    agent: { session: { id: `brep-test-${sessionCounter}`, header: { cwd } } },
    signal: new AbortController().signal,
  }
  const call = (op, args) => executeBrep({ op, args }, exec, { stateDir, cwd })
  return { call, stateDir, cwd }
}

function text(value) {
  return render(null, value).map((block) => block.text).join('\n')
}

function approx(actual, expected, eps = 1e-4) {
  assert.ok(Math.abs(actual - expected) <= eps, `${actual} != ${expected}`)
}

test('the tool is one B-rep door: op + args, with a renderer', () => {
  const tool = createBrepTool()
  assert.equal(tool.name, 'brep')
  assert.deepEqual(tool.parameters.required, ['op'])
  assert.equal(typeof tool.output.render, 'function')
  assert.ok(tool.description.includes('OpenCASCADE'))
  assert.ok(tool.parameters.properties.args.description.includes('fillet'))
})

test('primitive box: exact topology, volume, area, bbox and face/edge details', async () => {
  const { call } = newSession()
  const box = await call('primitive', { kind: 'box', size: [10, 20, 30] })
  assert.equal(box.ok, true, text(box))
  assert.equal(box.shape, 's1')
  assert.equal(box.valid, true)
  assert.deepEqual(box.counts, { solids: 1, shells: 1, faces: 6, edges: 12, vertices: 8 })
  assert.equal(box.volume, 6000)
  assert.equal(box.area, 2200)
  assert.deepEqual(box.bbox, [0, 0, 0, 10, 20, 30])
  assert.deepEqual(box.centroid, [5, 10, 15])

  const faces = await call('inspect', { shape: 's1', detail: 'faces' })
  assert.equal(faces.ok, true)
  assert.equal(faces.faces.length, 6)
  assert.ok(faces.faces.every((face) => face.type === 'Plane'))
  assert.deepEqual(faces.faces.map((face) => face.area).sort((a, b) => a - b), [200, 200, 300, 300, 600, 600])

  const edges = await call('inspect', { shape: 's1', detail: 'edges' })
  assert.equal(edges.edges.length, 12)
  assert.ok(edges.edges.every((edge) => edge.type === 'Line'))
  assert.deepEqual(edges.edges.map((edge) => edge.length).sort((a, b) => a - b), [10, 10, 10, 10, 20, 20, 20, 20, 30, 30, 30, 30])
})

test('transform: scale about origin, rotate about origin, then translate', async () => {
  const { call } = newSession()
  await call('primitive', { kind: 'box', size: [10, 20, 30] })
  const moved = await call('transform', { shape: 's1', translate: [100, 0, 0] })
  assert.equal(moved.ok, true, text(moved))
  assert.deepEqual(moved.bbox, [100, 0, 0, 110, 20, 30])

  const rotated = await call('transform', { shape: 's1', rotate: [0, 0, 1, 90] })
  assert.equal(rotated.ok, true)
  assert.ok(Math.abs(rotated.bbox[0] + 20) < 1e-3, JSON.stringify(rotated.bbox))
  assert.ok(Math.abs(rotated.bbox[3]) < 1e-3)
  assert.ok(Math.abs(rotated.bbox[4] - 10) < 1e-3)
})

test('Boolean cut through an exactly aligned cylinder matches analytic volume', async () => {
  const { call } = newSession()
  await call('primitive', { kind: 'box', size: [10, 10, 10] })
  await call('primitive', { kind: 'cylinder', size: [2, 20] })
  await call('transform', { shape: 's2', translate: [5, 5, 0] })
  const cut = await call('boolean', { a: 's1', b: 's3', kind: 'cut' })
  assert.equal(cut.ok, true, text(cut))
  assert.equal(cut.valid, true)
  approx(cut.volume, 1000 - Math.PI * 2 * 2 * 10, 0.05)
  assert.ok(cut.counts.faces > 6)
})

test('fillet and chamfer operate on edge ids, create new handles, and change mass', async () => {
  const { call } = newSession()
  await call('primitive', { kind: 'box', size: [10, 20, 30] })
  const fillet = await call('fillet', { shape: 's1', radius: 2, edges: [1] })
  assert.equal(fillet.ok, true, text(fillet))
  assert.equal(fillet.valid, true)
  assert.equal(fillet.edges[0], 1)
  approx(fillet.volume, 5974.24778, 0.01)
  assert.equal(fillet.counts.faces, 7)

  const chamfer = await call('chamfer', { shape: 's1', distance: 2, edges: [1] })
  assert.equal(chamfer.ok, true, text(chamfer))
  assert.equal(chamfer.valid, true)
  assert.ok(chamfer.volume < 6000)
  assert.ok(chamfer.volume > 5900)
})

test('section returns a new edge shape with measurable cut length', async () => {
  const { call } = newSession()
  await call('primitive', { kind: 'box', size: [10, 20, 30] })
  const section = await call('section', { shape: 's1', origin: [5, 10, 15], normal: [0, 0, 1] })
  assert.equal(section.ok, true, text(section))
  assert.equal(section.counts.edges, 4)
  approx(section.edge_length, 60, 1e-3)
  assert.equal(section.counts.faces, 0)
  assert.ok(text(section).includes('section edge length=60'))
})

test('export and re-import round-trip: STEP, BREP, IGES, STL all work', async () => {
  const { call, cwd } = newSession()
  await call('primitive', { kind: 'box', size: [10, 20, 30] })
  for (const [format, name] of [['step', 'out.step'], ['brep', 'out.brep'], ['iges', 'out.iges'], ['stl', 'out.stl']]) {
    const out = await call('export', { shape: 's1', path: name })
    assert.equal(out.ok, true, text(out))
    const full = path.join(cwd, name)
    assert.ok(existsSync(full), full)
    assert.ok(statSync(full).size > 100, full)
    if (format === 'stl') assert.ok(readFileSync(full, 'utf8').trimStart().startsWith('solid'))
  }

  const step = await call('import', { path: 'out.step' })
  assert.equal(step.ok, true, text(step))
  assert.equal(step.shape, 's2')
  assert.equal(step.volume, 6000)
  assert.equal(step.counts.faces, 6)

  const brp = await call('import', { path: path.join(cwd, 'out.brep') })
  assert.equal(brp.ok, true, text(brp))
  assert.equal(brp.shape, 's3')
  assert.equal(brp.volume, 6000)

  const igs = await call('import', { path: 'out.iges' })
  assert.equal(igs.ok, true, text(igs))
  approx(igs.volume, 6000, 0.01)
})

test('state: list, delete, unknown handles, and invalid operations stay clean', async () => {
  const { call } = newSession()
  await call('primitive', { kind: 'sphere', size: 3 })
  await call('primitive', { kind: 'torus', size: [10, 2] })
  const listed = await call('list')
  assert.equal(listed.ok, true)
  assert.deepEqual(listed.shapes.map((shape) => shape.shape), ['s1', 's2'])
  assert.equal(listed.shapes[0].counts.faces, 1)

  const deleted = await call('delete', { shape: 's2' })
  assert.equal(deleted.ok, true)
  assert.equal((await call('list')).shapes.length, 1)
  const missing = await call('inspect', { shape: 's2' })
  assert.equal(missing.ok, false)
  assert.equal(missing.error.code, 'UNKNOWN_SHAPE')
  assert.ok(text(missing).includes('UNKNOWN_SHAPE'))

  const unknownOp = await call('divide')
  assert.equal(unknownOp.ok, false)
  assert.equal(unknownOp.error.code, 'UNKNOWN_OP')

  const invalidFillet = await call('fillet', { shape: 's1', radius: 0, edges: [1] })
  assert.equal(invalidFillet.ok, false)
  assert.equal(invalidFillet.error.code, 'INVALID_ARGUMENT')

  const noFile = await call('import', { path: 'no-such-file.step' })
  assert.equal(noFile.ok, false)
  assert.equal(noFile.error.code, 'FILE_NOT_FOUND')
})

test('help is available without creating a shape', async () => {
  const { call } = newSession()
  const help = await call('help')
  assert.equal(help.ok, true)
  assert.ok(help.text.includes('primitive'))
  assert.ok(help.text.includes('section'))
  assert.ok(text(help).includes('boolean'))
})

test('inspecting a large face list respects limit and reports truncation', async () => {
  const { call } = newSession()
  await call('primitive', { kind: 'box', size: [10, 20, 30] })
  const page = await call('inspect', { shape: 's1', detail: 'faces', limit: 1 })
  assert.equal(page.ok, true)
  assert.equal(page.faces.length, 1)
  assert.equal(page.faces_truncated, 6)
  assert.ok(text(page).includes('raise limit'))
})

// ---------------------------------------------------------------------------
// 0.2.0 regressions: section correctness, validity gates, handles/hash,
// numeric scale, units/format, geometry semantics, clean/distance.
// ---------------------------------------------------------------------------

test('section: default origin is the bbox centre and any in-plane origin gives the same cut', async () => {
  const { call } = newSession()
  await call('primitive', { kind: 'box', size: [10, 20, 30] })

  const auto = await call('section', { shape: 's1' })
  assert.equal(auto.ok, true, text(auto))
  assert.deepEqual(auto.origin, [5, 10, 15])
  assert.deepEqual(auto.normal, [0, 0, 1])
  approx(auto.edge_length, 60, 1e-6)
  assert.equal(auto.counts.edges, 4)

  // Same plane, wildly different in-plane origin points: 0.1.0 returned
  // 32.2497 / 30.2497 / 22.2497 / NO_SECTION instead of 60.
  for (const origin of [[0, 0, 15], [1000, 1000, 15], [5, 10, 15]]) {
    const cut = await call('section', { shape: 's1', origin, normal: [0, 0, 1] })
    assert.equal(cut.ok, true, text(cut))
    approx(cut.edge_length, 60, 1e-6)
    assert.equal(cut.counts.edges, 4)
  }

  const top = await call('section', { shape: 's1', origin: [5, 10, 30] })
  assert.equal(top.ok, true, text(top))
  approx(top.edge_length, 60, 1e-6)
  const miss = await call('section', { shape: 's1', origin: [5, 10, 50] })
  assert.equal(miss.ok, false)
  assert.equal(miss.error.code, 'NO_SECTION')

  // Translated box: 0.1.0 mixed the axes into [0, 30, 15]; true centre is this.
  const moved = await call('transform', { shape: 's1', translate: [10000, 10000, 0] })
  assert.equal(moved.ok, true)
  const autoMoved = await call('section', { shape: moved.shape })
  assert.deepEqual(autoMoved.origin, [10005, 10010, 15])
  approx(autoMoved.edge_length, 60, 1e-6)
  const far = await call('section', { shape: moved.shape, origin: [10105, 10010, 15] })
  assert.equal(far.ok, true, text(far))
  approx(far.edge_length, 60, 1e-6)
})

test('section filled:true reports area, loop count and centroid (box, flange, overlap union)', async () => {
  const { call } = newSession()
  await call('primitive', { kind: 'box', size: [10, 20, 30] })
  const box = await call('section', { shape: 's1', filled: true })
  assert.equal(box.ok, true, text(box))
  assert.equal(box.filled, true)
  approx(box.area, 200, 1e-6)
  assert.equal(box.loop_count, 1)
  assert.deepEqual(box.centroid, [5, 10, 15])
  approx(box.edge_length, 60, 1e-6)
  assert.ok(text(box).includes('area=200'))

  const flange = await call('import', { path: FLANGE })
  assert.equal(flange.ok, true, text(flange))
  const z3 = await call('section', { shape: flange.shape, origin: [0, 0, 3], normal: [0, 0, 1], filled: true })
  assert.equal(z3.ok, true, text(z3))
  approx(z3.area, 1547.0459, 0.01)
  approx(z3.edge_length, 285.2566, 0.01)
  assert.equal(z3.loop_count, 8)
  assert.equal(z3.centroid[0], 0)
  assert.equal(z3.centroid[1], 0)
  approx(z3.centroid[2], 3, 1e-9)

  const z10 = await call('section', { shape: flange.shape, origin: [0, 0, 10], normal: [0, 0, 1], filled: true })
  assert.equal(z10.ok, true, text(z10))
  approx(z10.area, 226.1947, 0.01)
  approx(z10.edge_length, 113.0973, 0.01)
  assert.equal(z10.loop_count, 2)

  // Multi-solid compound: intersecting each solid separately gave 10 edges /
  // length 70; the union rectangle is 15x10 -> perimeter 50, area 150, 1 loop.
  const overlap = await call('import', { path: OVERLAP })
  assert.equal(overlap.ok, true, text(overlap))
  const union = await call('section', { shape: overlap.shape, origin: [0, 0, 5], normal: [0, 0, 1], filled: true })
  assert.equal(union.ok, true, text(union))
  assert.equal(union.counts.edges, 8)
  approx(union.edge_length, 50, 1e-6)
  approx(union.area, 150, 1e-6)
  assert.equal(union.loop_count, 1)
  assert.deepEqual(union.centroid, [7.5, 5, 5])
})

test('an invalid fillet result fails as FILLET_INVALID and never becomes an ok:true handle', async () => {
  const { call } = newSession()
  await call('primitive', { kind: 'box', size: [10, 20, 30] })

  // 0.1.0: ok:true, valid:false, volume 7936.83 (bigger than the box), bbox outside 0..30.
  const bad = await call('fillet', { shape: 's1', radius: 5.1 })
  assert.equal(bad.ok, false)
  assert.equal(bad.error.code, 'FILLET_INVALID')
  assert.ok(/invalid geometry/i.test(bad.error.message))
  assert.ok(text(bad).includes('FILLET_INVALID'))
  assert.deepEqual((await call('list')).shapes.map((shape) => shape.shape), ['s1'])
  assert.equal((await call('inspect', { shape: 's2' })).error.code, 'UNKNOWN_SHAPE')

  // A failed operation must not burn a handle number either.
  const next = await call('primitive', { kind: 'sphere', size: 1 })
  assert.equal(next.ok, true, text(next))
  assert.equal(next.shape, 's2')

  const tooBig = await call('fillet', { shape: 's1', radius: 5 })
  assert.equal(tooBig.ok, false)
  assert.equal(tooBig.error.code, 'FILLET_FAILED')
})

test('disjoint intersect is EMPTY_RESULT and an empty stored shape is refused by inspect/export', async () => {
  const { call, stateDir, cwd } = newSession()
  await call('primitive', { kind: 'box', size: [10, 10, 10] })
  await call('primitive', { kind: 'box', size: [10, 10, 10] })
  const moved = await call('transform', { shape: 's2', translate: [20, 0, 0] })
  assert.equal(moved.ok, true)

  const inter = await call('boolean', { a: 's1', b: moved.shape, kind: 'intersect' })
  assert.equal(inter.ok, false)
  assert.equal(inter.error.code, 'EMPTY_RESULT')
  assert.ok(/no shared volume/i.test(inter.error.message))
  assert.ok(text(inter).includes('EMPTY_RESULT'))
  assert.deepEqual((await call('list')).shapes.map((shape) => shape.shape), ['s1', 's2', 's3'])

  // A cut that removes all material is also an explicit EMPTY_RESULT.
  await call('primitive', { kind: 'box', size: [30, 30, 30] })
  const wiped = await call('boolean', { a: 's1', b: 's4', kind: 'cut' })
  assert.equal(wiped.ok, false)
  assert.equal(wiped.error.code, 'EMPTY_RESULT')

  // Face-touching boxes do share a face, but have no shared volume: the message
  // must not claim there is no shared face/edge/vertex (0.2.0 wording bug).
  await call('primitive', { kind: 'box', size: [10, 10, 10] })
  const touchingMoved = await call('transform', { shape: 's5', translate: [10, 0, 0] })
  const touching = await call('boolean', { a: 's1', b: touchingMoved.shape, kind: 'intersect' })
  assert.equal(touching.ok, false)
  assert.equal(touching.error.code, 'EMPTY_RESULT')
  assert.ok(/no shared volume/i.test(touching.error.message))
  assert.ok(!/no shared volume, face/i.test(touching.error.message))

  // Simulate a legacy empty handle file: inspect and export must refuse it.
  writeFileSync(path.join(stateDir, 's99.brep'), EMPTY_BREP, 'utf8')
  const inspected = await call('inspect', { shape: 's99' })
  assert.equal(inspected.ok, false)
  assert.equal(inspected.error.code, 'EMPTY_SHAPE')
  const exported = await call('export', { shape: 's99', path: 'empty.step' })
  assert.equal(exported.ok, false)
  assert.equal(exported.error.code, 'EMPTY_SHAPE')
  assert.equal(existsSync(path.join(cwd, 'empty.step')), false)

  // list must not present an empty legacy compound as a valid shape.
  const legacyList = await call('list')
  const legacyEmpty = legacyList.shapes.find((shape) => shape.shape === 's99')
  assert.ok(legacyEmpty, 'empty legacy handle should still be listed')
  assert.equal(legacyEmpty.valid, false)
  assert.equal(legacyEmpty.empty, true)
  assert.ok(legacyList.warnings.some((line) => line.includes('s99') && line.includes('EMPTY_SHAPE')))
})

test('handles are monotonic, never reused after delete, and tombstones are recorded', async () => {
  const { call, stateDir } = newSession()
  await call('primitive', { kind: 'sphere', size: 3 })
  await call('primitive', { kind: 'torus', size: [10, 2] })
  assert.equal((await call('delete', { shape: 's2' })).ok, true)

  const cylinder = await call('primitive', { kind: 'cylinder', size: [2, 5] })
  assert.equal(cylinder.ok, true, text(cylinder))
  assert.equal(cylinder.shape, 's3') // 0.1.0 reused s2 here

  const old = await call('inspect', { shape: 's2' })
  assert.equal(old.ok, false)
  assert.equal(old.error.code, 'UNKNOWN_SHAPE')
  assert.ok(old.error.message.includes('deleted'))
  assert.ok(old.error.message.includes('never reused'))
  assert.deepEqual((await call('list')).shapes.map((shape) => shape.shape), ['s1', 's3'])

  await call('delete', { shape: 's1' })
  const another = await call('primitive', { kind: 'box', size: [1, 1, 1] })
  assert.equal(another.shape, 's4')
  const meta = JSON.parse(readFileSync(path.join(stateDir, 'state.json'), 'utf8'))
  assert.equal(meta.next, 5)
  assert.deepEqual(meta.deleted, ['s2', 's1'])
})

test('list reports corrupt handles instead of silently swallowing them', async () => {
  const { call, stateDir } = newSession()
  await call('primitive', { kind: 'box', size: [10, 20, 30] })
  await call('primitive', { kind: 'sphere', size: 3 })
  writeFileSync(path.join(stateDir, 's1.brep'), 'not a BREP file\n')

  const listed = await call('list')
  assert.equal(listed.ok, true)
  assert.deepEqual(listed.shapes.map((shape) => shape.shape), ['s2'])
  assert.equal(listed.corrupt.length, 1)
  assert.equal(listed.corrupt[0].shape, 's1')
  assert.equal(listed.corrupt[0].error.code, 'LOAD_FAILED')
  assert.ok(text(listed).includes('corrupt s1'))
  assert.ok(text(listed).includes('LOAD_FAILED'))

  const bad = await call('inspect', { shape: 's1' })
  assert.equal(bad.ok, false)
  assert.equal(bad.error.code, 'LOAD_FAILED')
})

test('topology_hash is stable across reloads and expected_hash rejects stale edge ids', async () => {
  const { call } = newSession()
  const box = await call('primitive', { kind: 'box', size: [10, 20, 30] })
  assert.match(box.topology_hash, /^sha256:[0-9a-f]{64}$/)
  const summary = await call('inspect', { shape: 's1' })
  assert.equal(summary.topology_hash, box.topology_hash)
  const listed = await call('inspect', { shape: 's1', detail: 'edges' })
  assert.equal(listed.topology_hash, box.topology_hash) // stable across load/save round-trip

  const fillet = await call('fillet', { shape: 's1', radius: 2, edges: [1] })
  assert.equal(fillet.ok, true, text(fillet))
  assert.notEqual(fillet.topology_hash, box.topology_hash)

  // Edge ids 2,3,4 exist on both shapes but denote different edges after the fillet.
  const stale = await call('fillet', { shape: 's2', radius: 0.5, edges: [2, 3, 4], expected_hash: box.topology_hash })
  assert.equal(stale.ok, false)
  assert.equal(stale.error.code, 'HASH_MISMATCH')
  assert.ok(text(stale).includes('HASH_MISMATCH'))
  assert.deepEqual((await call('list')).shapes.map((shape) => shape.shape), ['s1', 's2'])

  const fresh = await call('inspect', { shape: 's2' })
  assert.equal(fresh.topology_hash, fillet.topology_hash)
  const guarded = await call('fillet', { shape: 's2', radius: 0.5, edges: [2, 3, 4], expected_hash: fresh.topology_hash })
  assert.equal(guarded.ok, true, text(guarded))
  assert.equal(guarded.valid, true)
  approx(guarded.volume, 5971.0962, 0.01)

  const chamfer = await call('chamfer', { shape: 's1', distance: 1, edges: [1], expected_hash: box.topology_hash })
  assert.equal(chamfer.ok, true, text(chamfer))
  const malformed = await call('fillet', { shape: 's1', radius: 1, edges: [1], expected_hash: 'nope' })
  assert.equal(malformed.ok, false)
  assert.equal(malformed.error.code, 'INVALID_ARGUMENT')
})

test('small-scale measurements keep significant digits (no absolute cut-off to zero)', async () => {
  const { call } = newSession()
  await call('primitive', { kind: 'box', size: [10, 20, 30] })
  const scaled = await call('transform', { shape: 's1', scale: 1e-4 })
  assert.equal(scaled.ok, true, text(scaled))
  assert.equal(scaled.valid, true)
  approx(scaled.volume, 6e-9, 1e-15)
  approx(scaled.area, 2.2e-5, 1e-12)
  approx(scaled.edge_length, 0.024, 1e-9)
  assert.deepEqual(scaled.bbox, [0, 0, 0, 0.001, 0.002, 0.003])
  approx(scaled.centroid[0], 0.0005, 1e-9)
  approx(scaled.centroid[1], 0.001, 1e-9)
  approx(scaled.centroid[2], 0.0015, 1e-9)

  const tiny = await call('transform', { shape: scaled.shape, scale: 1e-4 })
  assert.equal(tiny.ok, true, text(tiny))
  approx(tiny.volume, 6e-21, 1e-30)
  approx(tiny.area, 2.2e-13, 1e-24)
  approx(tiny.bbox[3], 1e-7, 1e-15)
  approx(tiny.bbox[5], 3e-7, 1e-15)
  assert.ok(Array.isArray(tiny.centroid))
  approx(tiny.centroid[0], 5e-8, 1e-15)
  approx(tiny.centroid[2], 1.5e-7, 1e-15)
})

test('STEP units are reported on import; export unit and format aliases work', async () => {
  const { call, cwd } = newSession()
  await call('primitive', { kind: 'box', size: [10, 20, 30] })

  const plain = await call('export', { shape: 's1', path: 'plain.step' })
  assert.equal(plain.ok, true, text(plain))
  assert.equal(plain.unit, 'MM')
  assert.equal(plain.format, 'step')
  const back = await call('import', { path: 'plain.step' })
  assert.equal(back.ok, true, text(back))
  assert.equal(back.volume, 6000)
  assert.equal(back.units.system, 'mm')
  assert.equal(back.units.system_length_unit, 1)
  assert.ok(Array.isArray(back.units.file_units) && back.units.file_units.length >= 1)
  assert.ok(text(back).includes('units:'))

  // Written in inches: the reader converts back to mm, so the volume is still 6000.
  const inch = await call('export', { shape: 's1', path: 'inch.step', unit: 'INCH' })
  assert.equal(inch.ok, true, text(inch))
  assert.equal(inch.unit, 'INCH')
  const inchBack = await call('import', { path: 'inch.step' })
  assert.equal(inchBack.ok, true, text(inchBack))
  approx(inchBack.volume, 6000, 0.001)
  assert.ok(inchBack.units.file_units.some((unit) => /inch/i.test(unit)), JSON.stringify(inchBack.units))

  // Case-insensitive formats and extension aliases (0.1.0 rejected "STEP" and "stp").
  const upper = await call('export', { shape: 's1', path: 'UP.STEP', format: 'STEP' })
  assert.equal(upper.ok, true, text(upper))
  assert.equal(upper.format, 'step')
  assert.ok(existsSync(path.join(cwd, 'UP.STEP')))
  const stp = await call('export', { shape: 's1', path: 'alias.stp', format: 'stp' })
  assert.equal(stp.ok, true, text(stp))
  assert.equal(stp.format, 'step')
  const brp = await call('export', { shape: 's1', path: 'alias.brp', format: 'BRP' })
  assert.equal(brp.ok, true, text(brp))
  assert.equal(brp.format, 'brep')
  const igs = await call('export', { shape: 's1', path: 'alias.igs', format: 'igs' })
  assert.equal(igs.ok, true, text(igs))
  assert.equal(igs.format, 'iges')

  const mismatch = await call('export', { shape: 's1', path: 'x.step', format: 'stl' })
  assert.equal(mismatch.ok, false)
  assert.equal(mismatch.error.code, 'INVALID_ARGUMENT')
  assert.ok(mismatch.error.message.includes('does not match'))
  const badFormat = await call('export', { shape: 's1', path: 'x.out', format: 'obj' })
  assert.equal(badFormat.ok, false)
  assert.equal(badFormat.error.code, 'UNSUPPORTED_FORMAT')
  const directory = await call('export', { shape: 's1', path: '.' })
  assert.equal(directory.ok, false)
  assert.equal(directory.error.code, 'INVALID_ARGUMENT')
  assert.ok(directory.error.message.includes('directory'))
  const badUnit = await call('export', { shape: 's1', path: 'x.step', unit: 'furlong' })
  assert.equal(badUnit.ok, false)
  assert.equal(badUnit.error.code, 'INVALID_ARGUMENT')
  const unitOnStl = await call('export', { shape: 's1', path: 'x.stl', unit: 'INCH' })
  assert.equal(unitOnStl.ok, false)
  assert.equal(unitOnStl.error.code, 'INVALID_ARGUMENT')

  writeFileSync(path.join(cwd, 'empty.step'), '')
  const emptyImport = await call('import', { path: 'empty.step' })
  assert.equal(emptyImport.ok, false)
  assert.equal(emptyImport.error.code, 'IMPORT_FAILED')
  assert.ok(/empty/i.test(emptyImport.error.message))
})

test('inspect detail:"geometry" on a box: vertices, outward plane normals and edge adjacency', async () => {
  const { call } = newSession()
  await call('primitive', { kind: 'box', size: [10, 20, 30] })
  const geometry = await call('inspect', { shape: 's1', detail: 'geometry' })
  assert.equal(geometry.ok, true, text(geometry))
  assert.equal(geometry.detail, 'geometry')
  assert.equal(geometry.vertices.length, 8)
  assert.equal(geometry.edges.length, 12)
  assert.equal(geometry.faces.length, 6)
  assert.equal(geometry.truncated, false)
  assert.equal(geometry.wire_count, 6)
  assert.deepEqual(geometry.totals, { vertices: 8, edges: 12, faces: 6, wires: 6 })

  const vertexSet = new Set(geometry.vertices.map((vertex) => vertex.point.map((value) => Math.round(value)).join(',')))
  assert.equal(vertexSet.size, 8)
  for (const x of [0, 10]) for (const y of [0, 20]) for (const z of [0, 30]) assert.ok(vertexSet.has(`${x},${y},${z}`), `${x},${y},${z}`)

  const faceIds = new Set(geometry.faces.map((face) => face.id))
  for (const edge of geometry.edges) {
    assert.equal(edge.type, 'Line')
    assert.equal(edge.start.length, 3)
    assert.equal(edge.end.length, 3)
    assert.equal(edge.closed, false)
    assert.equal(edge.adjacent_faces.length, 2)
    assert.notEqual(edge.adjacent_faces[0], edge.adjacent_faces[1])
    assert.ok(edge.adjacent_faces.every((id) => faceIds.has(id)))
    assert.ok([10, 20, 30].includes(edge.length), String(edge.length))
    assert.ok(edge.line && edge.line.direction.length === 3)
    // Each edge's adjacent faces both list that edge id.
    for (const faceId of edge.adjacent_faces) {
      const face = geometry.faces.find((item) => item.id === faceId)
      assert.ok(face.edges.includes(edge.id), `face ${faceId} missing edge ${edge.id}`)
    }
  }

  const normals = geometry.faces.map((face) => face.normal.map((value) => Math.round(value)).join(',')).sort()
  assert.deepEqual(normals, ['-1,0,0', '0,-1,0', '0,0,-1', '0,0,1', '0,1,0', '1,0,0'])
  for (const face of geometry.faces) {
    assert.equal(face.type, 'Plane')
    assert.equal(face.wire_count, 1)
    assert.equal(face.edges.length, 4)
    assert.ok([200, 300, 600].includes(face.area), String(face.area))
    // Outward check: the plane origin lies on the side the normal points to,
    // away from the bbox centre [5,10,15].
    const outward = face.normal[0] * (face.origin[0] - 5) + face.normal[1] * (face.origin[1] - 10) + face.normal[2] * (face.origin[2] - 15)
    assert.ok(outward > 0, JSON.stringify(face))
    assert.ok(Math.abs(Math.hypot(...face.normal) - 1) < 1e-9)
  }

  // The legacy summary (and detail:"faces") is unchanged in shape and numbers.
  const summary = await call('inspect', { shape: 's1' })
  assert.equal(summary.faces, undefined)
  assert.equal(summary.vertices, undefined)
  assert.equal(summary.volume, 6000)
  assert.ok(text(summary).startsWith('s1: solid; 1 solid, 1 shell, 6 face, 12 edge, 8 vertex; volume=6000 area=2200; bbox=[0, 0, 0, 10, 20, 30]; centroid=[5, 10, 15]'))
  const simple = await call('inspect', { shape: 's1', detail: 'faces' })
  assert.equal(simple.faces.length, 6)
  assert.equal(simple.faces[0].normal, undefined)
  assert.equal(simple.faces[0].wire_count, undefined)
  assert.match(simple.topology_hash, /^sha256:/)

  // limit truncates every geometry list and says so explicitly.
  const page = await call('inspect', { shape: 's1', detail: 'geometry', limit: 2 })
  assert.equal(page.vertices.length, 2)
  assert.equal(page.edges.length, 2)
  assert.equal(page.faces.length, 2)
  assert.equal(page.truncated, true)
  assert.equal(page.vertices_truncated, 8)
  assert.equal(page.edges_truncated, 12)
  assert.equal(page.faces_truncated, 6)
  assert.ok(text(page).includes('TRUNCATED'))

  // detail:"all" carries the same rich geometry (superset of the old faces/edges).
  const all = await call('inspect', { shape: 's1', detail: 'all', limit: 100 })
  assert.equal(all.vertices.length, 8)
  assert.equal(all.edges.length, 12)
  assert.equal(all.faces.length, 6)
  assert.ok(Array.isArray(all.edges[0].adjacent_faces))
  assert.ok(Array.isArray(all.faces[0].normal))
})

test('inspect detail:"geometry" on a cylinder: circle edges, closed flags and axis/radius', async () => {
  const { call } = newSession()
  await call('primitive', { kind: 'cylinder', size: [3, 10] })
  const geometry = await call('inspect', { shape: 's1', detail: 'geometry' })
  assert.equal(geometry.ok, true, text(geometry))

  const cylinders = geometry.faces.filter((face) => face.type === 'Cylinder')
  assert.equal(cylinders.length, 1)
  assert.equal(cylinders[0].radius, 3)
  assert.deepEqual(cylinders[0].axis_dir, [0, 0, 1])
  assert.deepEqual(cylinders[0].axis_point, [0, 0, 0])
  assert.equal(cylinders[0].wire_count, 1)
  approx(cylinders[0].area, 2 * Math.PI * 3 * 10, 0.01)

  const planes = geometry.faces.filter((face) => face.type === 'Plane')
  assert.equal(planes.length, 2)
  const planeNormals = planes.map((face) => face.normal.map((value) => Math.round(value)).join(',')).sort()
  assert.deepEqual(planeNormals, ['0,0,-1', '0,0,1'])
  for (const face of planes) {
    assert.equal(face.wire_count, 1)
    assert.ok(Math.abs(face.area - Math.PI * 9) < 0.01)
  }

  const circles = geometry.edges.filter((edge) => edge.type === 'Circle')
  assert.equal(circles.length, 2)
  for (const edge of circles) {
    assert.equal(edge.closed, true)
    assert.equal(edge.adjacent_faces.length, 2)
    assert.equal(edge.circle.radius, 3)
    assert.equal(edge.circle.normal[2], 1)
    assert.deepEqual(edge.start, edge.end) // closed circle endpoint
    approx(edge.length, 2 * Math.PI * 3, 0.01)
  }
  assert.equal(geometry.vertices.length, 2)
  assert.equal(geometry.totals.wires, 3)

  const page = await call('inspect', { shape: 's1', detail: 'geometry', limit: 1 })
  assert.equal(page.truncated, true)
  assert.equal(page.vertices_truncated, 2)
  assert.equal(page.edges_truncated, 3)
  assert.equal(page.faces_truncated, 3)
})

test('inspect detail:"geometry" on the flange: cylinder radii, axes and the six-bolt R16.5 pattern', async () => {
  const { call } = newSession()
  const flange = await call('import', { path: FLANGE })
  assert.equal(flange.ok, true, text(flange))
  approx(flange.volume, 11996.6113707044, 1e-9)
  assert.deepEqual(flange.counts, { solids: 1, shells: 1, faces: 12, edges: 27, vertices: 18 })

  const geometry = await call('inspect', { shape: flange.shape, detail: 'geometry' })
  assert.equal(geometry.ok, true, text(geometry))
  assert.equal(geometry.wire_count, 27)
  assert.equal(geometry.totals.wires, 27)
  assert.equal(geometry.truncated, false)

  const cylinders = geometry.faces.filter((face) => face.type === 'Cylinder')
  assert.equal(cylinders.length, 9)
  assert.deepEqual(cylinders.map((face) => face.radius).sort((a, b) => a - b), [2.4, 2.4, 2.4, 2.4, 2.4, 2.4, 7, 11, 24])

  const bolts = cylinders.filter((face) => face.radius === 2.4)
  assert.equal(bolts.length, 6)
  const centers = new Set()
  for (const bolt of bolts) {
    assert.equal(Math.abs(bolt.axis_dir[2]), 1)
    assert.ok(Math.abs(bolt.axis_dir[0]) < 1e-9 && Math.abs(bolt.axis_dir[1]) < 1e-9)
    approx(Math.hypot(bolt.axis_point[0], bolt.axis_point[1]), 16.5, 0.01)
    assert.equal(bolt.wire_count, 1)
    centers.add(`${bolt.axis_point[0].toFixed(3)},${bolt.axis_point[1].toFixed(3)}`)
  }
  assert.equal(centers.size, 6)
  assert.ok(bolts.some((bolt) => Math.abs(bolt.axis_point[0] - 16.5) < 1e-6 && Math.abs(bolt.axis_point[1]) < 1e-6))
  assert.ok(bolts.some((bolt) => Math.abs(bolt.axis_point[0] + 16.5) < 1e-6 && Math.abs(bolt.axis_point[1]) < 1e-6))

  const main = cylinders.filter((face) => face.radius >= 7).sort((a, b) => a.radius - b.radius)
  assert.deepEqual(main.map((face) => face.radius), [7, 11, 24])
  for (const face of main) assert.equal(face.axis_dir[2], 1)

  const planes = geometry.faces.filter((face) => face.type === 'Plane')
  assert.equal(planes.length, 3)
  assert.ok(planes.some((face) => face.normal[2] === 1 && face.origin[2] === 6 && face.wire_count === 8))
  assert.ok(planes.some((face) => face.normal[2] === -1 && face.origin[2] === 0 && face.wire_count === 8))
  assert.ok(planes.some((face) => face.normal[2] === 1 && face.origin[2] === 18 && face.wire_count === 2))
  // 8 + 8 + 2 plane wires + 9 cylinder wires (one each) = 27
  assert.equal(planes.reduce((total, face) => total + face.wire_count, 0) + cylinders.reduce((total, face) => total + face.wire_count, 0), 27)
})

test('clean unifies same-domain faces; distance measures the minimum gap', async () => {
  const { call } = newSession()
  await call('primitive', { kind: 'box', size: [10, 10, 10] })
  await call('primitive', { kind: 'box', size: [10, 10, 10] })
  const moved = await call('transform', { shape: 's2', translate: [10, 0, 0] })
  const fused = await call('boolean', { a: 's1', b: moved.shape, kind: 'fuse' })
  assert.equal(fused.ok, true, text(fused))
  assert.equal(fused.volume, 2000)
  assert.equal(fused.counts.faces, 10) // fuse alone does not merge the coplanar faces

  const cleaned = await call('clean', { shape: fused.shape })
  assert.equal(cleaned.ok, true, text(cleaned))
  assert.equal(cleaned.valid, true)
  assert.equal(cleaned.faces_before, 10)
  assert.equal(cleaned.faces_after, 6)
  assert.equal(cleaned.counts.faces, 6)
  assert.equal(cleaned.volume, 2000)

  const gapBox = await call('primitive', { kind: 'box', size: [10, 10, 10] })
  const placed = await call('transform', { shape: gapBox.shape, translate: [11, 0, 0] })
  const gap = await call('distance', { a: 's1', b: placed.shape })
  assert.equal(gap.ok, true, text(gap))
  approx(gap.distance, 1, 1e-9)
  assert.equal(gap.touching, false)
  assert.ok(Array.isArray(gap.point_a) && gap.point_a.length === 3)
  assert.ok(Array.isArray(gap.point_b) && gap.point_b.length === 3)

  const overlap = await call('distance', { a: 's1', b: 's4' })
  assert.equal(overlap.ok, true, text(overlap))
  approx(overlap.distance, 0, 1e-9)
  assert.equal(overlap.touching, true)
})

// ---------------------------------------------------------------------------
// 0.2.1 regressions from the independent verification (verify-brep2):
// shoulder-plane section boundaries, coordinate precision, distance tolerance,
// empty legacy shapes in list, truncation text.
// ---------------------------------------------------------------------------

test('section on a shoulder plane merges coplanar regions: flange z=6 is the 8-loop perimeter', async () => {
  const { call } = newSession()
  const flange = await call('import', { path: FLANGE })
  assert.equal(flange.ok, true, text(flange))

  // z=6 is the top of the flange disc == the shoulder where the hub starts.
  // 0.2.0: area was right but edge_length=354.37, loop_count=10, region_faces=2,
  // counts.edges=9 (an extra r=11 interface circle) and 10 wires.
  const z6 = await call('section', { shape: flange.shape, origin: [0, 0, 6], normal: [0, 0, 1], filled: true })
  assert.equal(z6.ok, true, text(z6))
  approx(z6.area, 1547.0459, 0.01)
  approx(z6.edge_length, 285.25661, 0.01)
  assert.equal(z6.loop_count, 8)
  assert.equal(z6.region_faces, 1)
  assert.equal(z6.counts.edges, 8)
  assert.equal(z6.boundary_ambiguous, false)
  assert.equal(z6.boundary_merged, true)
  assert.equal(z6.centroid[2], 6)

  const g6 = await call('inspect', { shape: z6.shape, detail: 'geometry' })
  assert.equal(g6.edges.length, 8)
  // The r=11 circle is the internal shoulder interface, not a boundary loop.
  const radii = g6.edges
    .filter((edge) => edge.type === 'Circle')
    .map((edge) => Math.round(edge.circle.radius * 10) / 10)
    .sort((a, b) => a - b)
  assert.deepEqual(radii, [2.4, 2.4, 2.4, 2.4, 2.4, 2.4, 7, 24])

  for (const [z, expectedLength, expectedLoops] of [[5.999, 285.25661, 8], [6.001, 113.09734, 2]]) {
    const near = await call('section', { shape: flange.shape, origin: [0, 0, z], normal: [0, 0, 1], filled: true })
    assert.equal(near.ok, true, text(near))
    approx(near.edge_length, expectedLength, 0.01)
    assert.equal(near.loop_count, expectedLoops)
    assert.equal(near.boundary_ambiguous, false)
  }

  // Without filled:true a shoulder plane is now boundary-accurate too.
  const unfilled = await call('section', { shape: flange.shape, origin: [0, 0, 6], normal: [0, 0, 1] })
  assert.equal(unfilled.ok, true, text(unfilled))
  approx(unfilled.edge_length, 285.25661, 0.01)
  assert.equal(unfilled.counts.edges, 8)
  assert.equal(unfilled.boundary_merged, true)
})

test('section on a stacked shoulder: z=10 is 80 / 1 loop / 4 edges, not 120 / 3 / 8', async () => {
  const { call } = newSession()
  await call('primitive', { kind: 'box', size: [20, 20, 10] })
  await call('primitive', { kind: 'box', size: [10, 10, 10] })
  const moved = await call('transform', { shape: 's2', translate: [5, 5, 10] })
  const fused = await call('boolean', { a: 's1', b: moved.shape, kind: 'fuse' })
  assert.equal(fused.ok, true, text(fused))

  const z10 = await call('section', { shape: fused.shape, origin: [10, 10, 10], normal: [0, 0, 1], filled: true })
  assert.equal(z10.ok, true, text(z10))
  approx(z10.area, 400, 1e-6)
  approx(z10.edge_length, 80, 1e-6)
  assert.equal(z10.loop_count, 1)
  assert.equal(z10.region_faces, 1)
  assert.equal(z10.counts.edges, 4)
  assert.equal(z10.boundary_ambiguous, false)
  assert.equal(z10.boundary_merged, true)
  assert.deepEqual(z10.centroid, [10, 10, 10])

  for (const [z, expectedArea, expectedLength, expectedLoops] of [[9.999, 400, 80, 1], [10.001, 100, 40, 1]]) {
    const near = await call('section', { shape: fused.shape, origin: [10, 10, z], normal: [0, 0, 1], filled: true })
    assert.equal(near.ok, true, text(near))
    approx(near.area, expectedArea, 1e-6)
    approx(near.edge_length, expectedLength, 1e-6)
    assert.equal(near.loop_count, expectedLoops)
  }
})

test('large coordinate offsets keep bbox width, centroid and section.origin self-consistent', async () => {
  const { call } = newSession()
  // scale 1e-8 box far from the origin: 8 significant digits collapsed bbox to a point.
  await call('primitive', { kind: 'box', size: [10, 20, 30] })
  const scaled = await call('transform', { shape: 's1', scale: 1e-8 })
  assert.equal(scaled.ok, true, text(scaled))
  const tinyFar = await call('transform', { shape: scaled.shape, translate: [100, 200, 300] })
  assert.equal(tinyFar.ok, true, text(tinyFar))
  approx(tinyFar.bbox[3] - tinyFar.bbox[0], 1e-7, 1e-13)
  approx(tinyFar.bbox[4] - tinyFar.bbox[1], 2e-7, 1e-13)
  approx(tinyFar.bbox[5] - tinyFar.bbox[2], 3e-7, 1e-13)
  assert.ok(tinyFar.bbox[3] > tinyFar.bbox[0])
  approx(tinyFar.centroid[0], 100.00000005, 1e-11)
  approx(tinyFar.centroid[1], 200.0000001, 1e-11)
  approx(tinyFar.centroid[2], 300.00000015, 1e-11)

  // A 10-wide box translated to 1e8 / 1e9 / 1e10: width must stay 10 and the
  // default section.origin must equal the reported bbox centre.
  const fresh = newSession()
  await fresh.call('primitive', { kind: 'box', size: [10, 20, 30] })
  for (const shift of [1e8, 1e9, 1e10]) {
    const moved = await fresh.call('transform', { shape: 's1', translate: [shift, 0, 0] })
    assert.equal(moved.ok, true, text(moved))
    approx(moved.bbox[3] - moved.bbox[0], 10, 1e-6)
    approx(moved.bbox[0], shift, 1e-6)
    approx(moved.centroid[0], shift + 5, 1e-6)
    const section = await fresh.call('section', { shape: moved.shape })
    assert.equal(section.ok, true, text(section))
    approx(section.origin[0], shift + 5, 1e-6)
    approx(section.origin[0], (moved.bbox[0] + moved.bbox[3]) / 2, 1e-6)
    approx(section.edge_length, 60, 1e-6)
    await fresh.call('delete', { shape: moved.shape })
    await fresh.call('delete', { shape: section.shape })
  }
})

test('distance.touching uses a scale-aware tolerance: a gap of 1 at 1e10 scale is not touching', async () => {
  const { call } = newSession()
  await call('primitive', { kind: 'box', size: [10, 10, 10] })
  const bigA = await call('transform', { shape: 's1', scale: 1e9 })
  await call('primitive', { kind: 'box', size: [10, 10, 10] })
  const bigB0 = await call('transform', { shape: 's3', scale: 1e9 })
  const bigB = await call('transform', { shape: bigB0.shape, translate: [10000000001, 0, 0] })
  assert.equal(bigB.ok, true, text(bigB))

  const gap = await call('distance', { a: bigA.shape, b: bigB.shape })
  assert.equal(gap.ok, true, text(gap))
  approx(gap.distance, 1, 1e-9)
  assert.equal(gap.touching, false) // 0.2.0 compared 1 <= 1e-9 * 1.7e10 and said true
  assert.ok(gap.tolerance > 0 && gap.tolerance < 0.1, String(gap.tolerance))
  assert.notDeepEqual(gap.point_a, gap.point_b)
  approx(gap.point_b[0] - gap.point_a[0], 1, 1e-9)

  // An explicit tolerance overrides the default.
  const padded = await call('distance', { a: bigA.shape, b: bigB.shape, tolerance: 2 })
  assert.equal(padded.ok, true, text(padded))
  assert.equal(padded.touching, true)
  assert.equal(padded.tolerance, 2)

  // Overlap stays "touching" at any scale.
  const overlap = await call('distance', { a: 's1', b: bigA.shape })
  assert.equal(overlap.ok, true, text(overlap))
  approx(overlap.distance, 0, 1e-9)
  assert.equal(overlap.touching, true)
})

test('truncation text at limit=1000 says the limit is final (no paging) instead of "raise limit"', () => {
  const hash = `sha256:${'0'.repeat(64)}`
  const base = {
    ok: true,
    op: 'inspect',
    detail: 'faces',
    limit: 1000,
    shape: 's1',
    shape_type: 'solid',
    valid: true,
    counts: { solids: 1, shells: 1, faces: 1080, edges: 1, vertices: 1 },
    bbox: null,
    volume: 0,
    area: 0,
    centroid: null,
    edge_length: 0,
    topology_hash: hash,
    faces: Array.from({ length: 1000 }, (_, index) => ({ id: index + 1, type: 'Plane', area: 1, center: [0, 0, 0] })),
    faces_truncated: 1080,
  }
  const full = text(base)
  assert.ok(full.includes('maximum (1000)'))
  assert.ok(full.includes('no offset/paging'))
  assert.ok(full.includes('80 more cannot be shown'))
  assert.ok(!full.includes('raise limit'))

  const smallLimit = { ...base, limit: 10, faces: base.faces.slice(0, 10) }
  assert.ok(text(smallLimit).includes('raise limit'))

  const geometry = {
    ...base,
    detail: 'geometry',
    vertices: [{ id: 1, point: [0, 0, 0] }],
    edges: [],
    faces: [],
    totals: { vertices: 1080, edges: 2160, faces: 1080, wires: 10 },
    truncated: true,
    vertices_truncated: 1080,
    edges_truncated: 2160,
    faces_truncated: 1080,
  }
  const geoText = text(geometry)
  assert.ok(geoText.includes('maximum limit (1000)'))
  assert.ok(!geoText.includes('raise limit'))
})

test('inspect geometry summarizes a BSpline surface instead of dumping poles', async () => {
  const { call } = newSession()
  const imported = await call('import', { path: path.join(here, 'fixtures', 'bspline-face.brep') })
  assert.equal(imported.ok, true, text(imported))
  assert.equal(imported.counts.faces, 1)
  approx(imported.area, 197.973606684073, 1e-9)

  const geometry = await call('inspect', { shape: imported.shape, detail: 'geometry' })
  assert.equal(geometry.ok, true, text(geometry))
  assert.equal(geometry.faces.length, 1)
  assert.equal(geometry.faces[0].type, 'BSplineSurface')
  assert.deepEqual(geometry.faces[0].bspline, {
    degree_u: 3, degree_v: 3, poles_u: 4, poles_v: 4, knots_u: 2, knots_v: 2, rational_u: false, rational_v: false,
  })
  assert.equal(geometry.faces[0].poles, undefined)
  assert.equal(geometry.faces[0].normal, undefined)
  assert.equal(geometry.faces[0].wire_count, 1)
  assert.deepEqual(geometry.edges.map((edge) => edge.type), ['BSplineCurve', 'BSplineCurve', 'BSplineCurve', 'BSplineCurve'])
})

test('metrics keep 15 significant digits: volume/area/edge_length show 6+ decimals in JSON and inspect text', async () => {
  const { call } = newSession()
  const flange = await call('import', { path: FLANGE })
  assert.equal(flange.ok, true, text(flange))

  // OCCT volume is 11996.611370704426. 0.2.1's 8 significant digits returned
  // 11996.611 (3 decimals), so a 6-decimal requirement could not be met via brep.
  assert.ok(Math.abs(flange.volume - 11996.6113707044) < 1e-9, String(flange.volume))
  const volumeDecimals = String(flange.volume).split('.')[1] ?? ''
  assert.ok(volumeDecimals.length >= 6, `volume=${flange.volume}`)
  const importedText = text(flange)
  assert.ok(importedText.includes('volume=11996.611370'), importedText.slice(0, 300))
  assert.ok(importedText.includes('area=6162.799476'), importedText.slice(0, 300))
  assert.match(importedText, /volume=\d+\.\d{6,}/)

  // inspect (summary text + JSON) is the read-back path: same 15-digit values.
  const inspected = await call('inspect', { shape: 's1' })
  assert.ok(Math.abs(inspected.volume - 11996.6113707044) < 1e-9)
  assert.ok(Math.abs(inspected.area - 6162.79947669412) < 1e-8)
  assert.ok(String(inspected.area).split('.')[1].length >= 6)
  assert.ok(String(inspected.edge_length).split('.')[1].length >= 6)
  const inspectedText = text(inspected)
  assert.ok(inspectedText.includes('volume=11996.611370'), inspectedText.slice(0, 300))
  assert.ok(inspectedText.includes('area=6162.799476'), inspectedText.slice(0, 300))

  // Exact values stay exact: no forced ".000000" and no toFixed(4) truncation.
  await call('primitive', { kind: 'box', size: [10, 20, 30] })
  const box = await call('inspect', { shape: 's2' })
  assert.equal(box.volume, 6000)
  assert.equal(box.area, 2200)
  assert.equal(box.edge_length, 240)
  assert.ok(text(box).startsWith('s2: solid; 1 solid, 1 shell, 6 face, 12 edge, 8 vertex; volume=6000 area=2200; bbox=[0, 0, 0, 10, 20, 30]; centroid=[5, 10, 15]'))
})
