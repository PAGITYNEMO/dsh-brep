/**
 * The `brep` tool: a door into the exact OpenCASCADE B-rep kernel.
 */
import { createHash } from 'node:crypto'
import { tmpdir } from 'node:os'
import path from 'node:path'
import { runBrepWorker, BrepBackendError } from './runner.js'

export const TOOL_NAME = 'brep'

export const DESCRIPTION =
  'Direct OpenCASCADE B-rep kernel: exact solids and topology, not a mesh. Handles (s1, s2, ...) persist per session and are never reused after delete. '
  + 'Create/import shapes, inspect topology, mass properties and geometric semantics (vertex coords, edge endpoints/adjacency, face normals/radii/axes), '
  + 'Boolean/fillet/chamfer/section/transform/clean/distance, and export STEP/BREP/IGES/STL. Call op:"help" for argument syntax.'

const ARGS_HINT =
  'Op args: primitive {kind:"box"|"cylinder"|"sphere"|"cone"|"torus", size}; import {path}; '
  + 'inspect {shape, detail?:"summary"|"faces"|"edges"|"geometry"|"all", limit?}; boolean {a,b,kind:"fuse"|"cut"|"intersect"}; '
  + 'transform {shape, translate?:[x,y,z], rotate?:[ax,ay,az,deg], scale?}; '
  + 'fillet {shape, radius, edges?:[ids], expected_hash?}; chamfer {shape, distance, edges?:[ids], expected_hash?}; '
  + 'section {shape, origin?:[x,y,z], normal?:[nx,ny,nz], filled?}; export {shape, path, format?, unit?}; '
  + 'list {}; delete {shape}; clean {shape}; distance {a,b,tolerance?}. '
  + 'Size: box [dx,dy,dz], cylinder [r,h], sphere r, cone [r1,r2,h], torus [R,r]. '
  + 'See op:"help" for examples.'

export const PARAMETERS = {
  type: 'object',
  required: ['op'],
  properties: {
    op: {
      type: 'string',
      enum: ['primitive', 'import', 'inspect', 'boolean', 'transform', 'fillet', 'chamfer', 'section', 'export', 'list', 'delete', 'clean', 'distance', 'help'],
      description: 'B-rep kernel operation.',
    },
    args: {
      type: 'object',
      description: ARGS_HINT,
    },
  },
}

export const OUTPUT_SCHEMA = {
  type: 'object',
  properties: {
    ok: { type: 'boolean' },
    op: { type: 'string' },
    shape: { type: 'string' },
    error: { type: 'object' },
  },
  required: ['ok'],
}

const tails = new Map()

/** Serialize operations for the same state dir: rewrite handles correctly. */
function withStateLock(key, task) {
  const previous = tails.get(key) ?? Promise.resolve()
  const run = previous.then(task, task)
  tails.set(key, run.then(() => undefined, () => undefined))
  return run
}

function sessionKey(exec) {
  const id = exec?.agent?.session?.id ?? exec?.sessionId ?? exec?.agent?.id ?? 'default'
  return createHash('sha1').update(String(id)).digest('hex').slice(0, 16)
}

export function stateDirectoryFor(exec, options = {}) {
  if (options.stateDir) return path.resolve(options.stateDir)
  const root = process.env.DSH_BREP_STATE_DIR
    ? path.resolve(process.env.DSH_BREP_STATE_DIR)
    : path.join(tmpdir(), 'dsh-brep')
  return path.join(root, sessionKey(exec))
}

function cwdFor(exec, options = {}) {
  const cwd = options.cwd
    ?? exec?.agent?.session?.header?.cwd
    ?? exec?.agent?.session?.meta?.cwd
    ?? exec?.agent?.cwd
    ?? process.cwd()
  return typeof cwd === 'string' && cwd.trim() ? path.resolve(cwd) : process.cwd()
}

function normalizeRequest(args) {
  if (args === null || typeof args !== 'object' || Array.isArray(args)) {
    return { error: { code: 'INVALID_ARGUMENT', message: 'arguments must be an object', fix: 'Use {"op":"primitive","args":{"kind":"box","size":[10,20,30]}}.' } }
  }
  const op = typeof args.op === 'string' ? args.op.trim() : ''
  if (!op) {
    return { error: { code: 'INVALID_ARGUMENT', message: 'op is required', fix: 'Try {"op":"help"} or {"op":"list"}.' } }
  }
  const topKeys = Object.keys(args).filter((key) => key !== 'op' && key !== 'args')
  let opArgs = args.args
  if (opArgs !== undefined && (opArgs === null || typeof opArgs !== 'object' || Array.isArray(opArgs))) {
    return { error: { code: 'INVALID_ARGUMENT', message: 'args must be an object', fix: 'Put operation fields inside args, e.g. {"op":"import","args":{"path":"part.step"}}.' } }
  }
  if (topKeys.length > 0) {
    if (opArgs !== undefined && Object.keys(opArgs).length > 0) {
      return { error: { code: 'INVALID_ARGUMENT', message: 'send operation fields inside args only, not at the top level', fix: 'Use {"op":"...", "args":{...}}.' } }
    }
    opArgs = Object.fromEntries(topKeys.map((key) => [key, args[key]]))
  }
  return { op, args: opArgs ?? {} }
}

export async function executeBrep(args, exec, options = {}) {
  const request = normalizeRequest(args)
  if (request.error) return { ok: false, error: request.error }
  const stateDir = stateDirectoryFor(exec, options)
  const cwd = cwdFor(exec, options)

  return withStateLock(stateDir, async () => {
    try {
      const response = await runBrepWorker({ state_dir: stateDir, cwd, op: request.op, args: request.args }, { signal: exec?.signal })
      if (response === null || typeof response !== 'object' || typeof response.ok !== 'boolean') {
        return { ok: false, error: { code: 'BACKEND_BAD_OUTPUT', message: 'brep worker returned an unexpected payload' } }
      }
      return response
    } catch (error) {
      if (error instanceof BrepBackendError) {
        return { ok: false, error: { code: error.code, message: error.message, ...(error.fix ? { fix: error.fix } : {}) } }
      }
      return { ok: false, error: { code: 'INTERNAL_ERROR', message: String(error?.message ?? error) } }
    }
  })
}

function failureLine(error) {
  if (error === null || typeof error !== 'object') return 'brep: ERROR — no detail.'
  const code = typeof error.code === 'string' ? error.code : 'ERROR'
  const message = String(error.message ?? '').replace(/\.$/, '')
  const fix = String(error.fix ?? '').replace(/\.$/, '')
  return `brep: ${code} — ${message}${fix === '' ? '.' : `. ${fix}.`}`
}

function fmt(value) {
  if (value === null || value === undefined) return 'n/a'
  if (typeof value !== 'number' || !Number.isFinite(value)) return String(value)
  if (value === 0 || Object.is(value, -0)) return '0'
  // 0.2.2: keep up to 15 significant digits (the worker rounds numeric output to
  // 15). toFixed(4) silently turned 47026.571722 into 47026.5717 in text even
  // when the JSON value was exact. Number(...).toString() drops trailing zeros,
  // so exact values stay 6000 / 2200 and tiny values keep e-notation.
  return Number(value.toPrecision(15)).toString()
}

function vec(values) {
  if (!Array.isArray(values)) return 'n/a'
  return `[${values.map(fmt).join(', ')}]`
}

function truncatedHint(shown, total, limit) {
  if (typeof limit === 'number' && limit >= 1000) {
    return `${shown} of ${total} — limit is at its maximum (1000); no offset/paging is available, so ${Math.max(0, total - shown)} more cannot be shown`
  }
  return `${shown} of ${total} — raise limit to see more`
}

function summaryLine(value) {
  const c = value.counts ?? {}
  const validity = value.valid === true ? '' : value.valid === false ? ' INVALID' : ''
  const bits = [
    `${value.shape}: ${value.shape_type ?? 'shape'}${validity}`,
    `${c.solids ?? 0} solid, ${c.shells ?? 0} shell, ${c.faces ?? 0} face, ${c.edges ?? 0} edge, ${c.vertices ?? 0} vertex`,
    `volume=${fmt(value.volume)} area=${fmt(value.area)}`,
    `bbox=${vec(value.bbox)}`,
  ]
  if (Array.isArray(value.centroid)) bits.push(`centroid=${vec(value.centroid)}`)
  return bits.join('; ')
}

function successText(value) {
  const op = value.op
  if (op === 'help') return String(value.text ?? '')
  if (op === 'primitive') return `created ${value.kind} -> ${summaryLine(value)}`
  if (op === 'import') {
    const units = value.units && typeof value.units === 'object' ? value.units : null
    const fileUnits = Array.isArray(units?.file_units) && units.file_units.length > 0 ? `[${units.file_units.join(', ')}]` : '[unknown]'
    const unitNote = units ? `; units: file=${fileUnits} -> ${units.system ?? 'mm'} (reader output)` : ''
    return `imported ${value.format} ${value.source_path} -> ${summaryLine(value)}${unitNote}`
  }
  if (op === 'boolean') return `${value.boolean}(${value.inputs?.join(', ')}) -> ${summaryLine(value)}`
  if (op === 'transform') return `transform ${value.source} ${value.applied?.join(' → ')} -> ${summaryLine(value)}`
  if (op === 'fillet') return `fillet ${value.source} edges=[${(value.edges ?? []).join(', ')}] radius=${fmt(value.radius)} -> ${summaryLine(value)}`
  if (op === 'chamfer') return `chamfer ${value.source} edges=[${(value.edges ?? []).join(', ')}] distance=${fmt(value.distance)} -> ${summaryLine(value)}`
  if (op === 'section') {
    let line = `section ${value.source} origin=${vec(value.origin)} normal=${vec(value.normal)} -> ${summaryLine(value)}; section edge length=${fmt(value.edge_length)}`
    if (value.filled === true) {
      line += `; filled: area=${fmt(value.area)} loops=${value.loop_count ?? 0} centroid=${vec(value.centroid)}${value.degenerate === true ? ' degenerate=true' : ''}`
    }
    if (typeof value.warning === 'string' && value.warning.length > 0) line += `; WARNING: ${value.warning}`
    return line
  }
  if (op === 'export') {
    const unit = value.unit ? `, unit=${value.unit}` : ''
    return `exported ${value.shape} -> ${value.path} (${String(value.format).toUpperCase()}, ${value.bytes} bytes${unit})`
  }
  if (op === 'delete') return `deleted ${value.shape}`
  if (op === 'clean') {
    return `clean ${value.source} -> ${summaryLine(value)}; faces ${value.faces_before} -> ${value.faces_after}, edges ${value.edges_before} -> ${value.edges_after}`
  }
  if (op === 'distance') {
    return `distance(${value.a}, ${value.b}) = ${fmt(value.distance)}; point_a=${vec(value.point_a)} point_b=${vec(value.point_b)}; touching=${value.touching === true} tolerance=${fmt(value.tolerance)}`
  }
  if (op === 'list') {
    const shapes = Array.isArray(value.shapes) ? value.shapes : []
    const corrupt = Array.isArray(value.corrupt) ? value.corrupt : []
    if (shapes.length === 0 && corrupt.length === 0) return 'brep: no shapes in this session yet — create one with op:"primitive" or op:"import".'
    const lines = shapes.map(summaryLine)
    for (const item of corrupt) {
      lines.push(`  corrupt ${item.shape}: ${item.error?.code ?? 'LOAD_FAILED'} — ${item.error?.message ?? 'unreadable handle'}`)
    }
    return lines.join('\n')
  }
  if (op === 'inspect') {
    const lines = [summaryLine(value)]
    if (typeof value.topology_hash === 'string') lines.push(`  topology_hash: ${value.topology_hash}`)
    if (Array.isArray(value.vertices)) {
      for (const vertex of value.vertices) lines.push(`  vertex ${vertex.id}: point=${vec(vertex.point)}`)
    }
    if (Array.isArray(value.faces)) {
      for (const face of value.faces) {
        if (typeof face.wire_count === 'number') {
          const bits = [`  face ${face.id}: ${face.type} area=${fmt(face.area)} center=${vec(face.center)} orientation=${face.orientation}`]
          if (Array.isArray(face.normal)) bits.push(`normal=${vec(face.normal)} origin=${vec(face.origin)}`)
          if (typeof face.radius === 'number') bits.push(`radius=${fmt(face.radius)}`)
          if (Array.isArray(face.axis_dir)) bits.push(`axis_dir=${vec(face.axis_dir)} axis_point=${vec(face.axis_point)}`)
          if (typeof face.ref_radius === 'number') bits.push(`ref_radius=${fmt(face.ref_radius)} semi_angle_deg=${fmt(face.semi_angle_deg)}`)
          if (Array.isArray(face.sphere_center)) bits.push(`sphere_center=${vec(face.sphere_center)}`)
          if (typeof face.major_radius === 'number') bits.push(`major_radius=${fmt(face.major_radius)} minor_radius=${fmt(face.minor_radius)}`)
          if (face.bspline) bits.push(`bspline=${JSON.stringify(face.bspline)}`)
          bits.push(`wires=${face.wire_count} edges=[${(face.edges ?? []).join(', ')}]`)
          lines.push(bits.join(' '))
        } else {
          lines.push(`  face ${face.id}: ${face.type} area=${fmt(face.area)} center=${vec(face.center)}`)
        }
      }
      if (value.faces_truncated !== undefined) lines.push(`  faces shown: ${truncatedHint(value.faces.length, value.faces_truncated, value.limit)}`)
    }
    if (Array.isArray(value.edges)) {
      for (const edge of value.edges) {
        if (Array.isArray(edge.start) && Array.isArray(edge.adjacent_faces)) {
          let line = `  edge ${edge.id}: ${edge.type} length=${fmt(edge.length)} start=${vec(edge.start)} end=${vec(edge.end)} closed=${edge.closed === true} adjacent_faces=[${edge.adjacent_faces.join(', ')}]`
          if (edge.circle && typeof edge.circle === 'object') line += ` circle(radius=${fmt(edge.circle.radius)} center=${vec(edge.circle.center)} normal=${vec(edge.circle.normal)})`
          if (edge.ellipse && typeof edge.ellipse === 'object') line += ` ellipse(major_radius=${fmt(edge.ellipse.major_radius)} minor_radius=${fmt(edge.ellipse.minor_radius)} center=${vec(edge.ellipse.center)} normal=${vec(edge.ellipse.normal)})`
          lines.push(line)
        } else {
          lines.push(`  edge ${edge.id}: ${edge.type} length=${fmt(edge.length)} center=${vec(edge.center)}`)
        }
      }
      if (value.edges_truncated !== undefined) lines.push(`  edges shown: ${truncatedHint(value.edges.length, value.edges_truncated, value.limit)}`)
    }
    if (Array.isArray(value.vertices) && value.totals && typeof value.totals === 'object') {
      const t = value.totals
      let truncNote = ''
      if (value.truncated === true) {
        truncNote = typeof value.limit === 'number' && value.limit >= 1000
          ? ' — TRUNCATED at the maximum limit (1000); no offset/paging is available'
          : ' — TRUNCATED at limit; raise limit to see more'
      }
      lines.push(`  geometry: ${t.vertices} vertices, ${t.edges} edges, ${t.faces} faces, ${t.wires} wires${truncNote}`)
    }
    return lines.join('\n')
  }
  return JSON.stringify(value)
}

export function render(_args, value) {
  if (value === null || typeof value !== 'object') return [{ type: 'text', text: 'brep: ERROR — no result.' }]
  if (value.ok === false || value.error) return [{ type: 'text', text: failureLine(value.error) }]
  if (value.ok !== true) return [{ type: 'text', text: 'brep: ERROR — unexpected result.' }]
  return [{ type: 'text', text: successText(value) }]
}

export function createBrepTool() {
  return {
    name: TOOL_NAME,
    description: DESCRIPTION,
    parameters: PARAMETERS,
    output: { schema: OUTPUT_SCHEMA, render },
    timeoutMs: 75_000,
    isConcurrencySafe: () => false,
    execute: executeBrep,
  }
}
