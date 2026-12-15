/**
 * Spawn the OpenCASCADE worker for one B-rep operation.
 *
 * The worker keeps no Python-level state: shape handles are files in a
 * per-session state_dir. STEP/IGES writers can print transfer statistics to
 * stdout, so the response is read from the last sentinel-prefixed line.
 */
import { spawn } from 'node:child_process'
import { fileURLToPath } from 'node:url'

const WORKER_PATH = fileURLToPath(new URL('../worker.py', import.meta.url))
const SENTINEL = '@@DSH_BREP@@'
const PROCESS_TIMEOUT_MS = 60_000
const MAX_STDOUT_BYTES = 2 * 1024 * 1024
const MAX_STDERR_BYTES = 32 * 1024

export class BrepBackendError extends Error {
  constructor(code, message, fix) {
    super(message)
    this.name = 'BrepBackendError'
    this.code = code
    this.fix = fix
  }
}

function candidates() {
  const commands = []
  const explicit = (process.env.DSH_BREP_PYTHON || process.env.DSH_MATH_PYTHON || '').trim()
  if (explicit) commands.push([explicit])
  commands.push(['python'], ['python3'])
  if (process.platform === 'win32') commands.push(['py', '-3'])
  const seen = new Set()
  return commands.filter((command) => {
    const key = command.join(' ')
    if (seen.has(key)) return false
    seen.add(key)
    return true
  })
}

function aborted() {
  return Object.assign(new Error('brep request aborted'), { kind: 'aborted' })
}

function runOnce(command, payload, signal) {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) { reject(aborted()); return }
    let child
    try {
      child = spawn(command[0], [...command.slice(1), WORKER_PATH], {
        windowsHide: true,
        stdio: ['pipe', 'pipe', 'pipe'],
        env: { ...process.env, PYTHONUTF8: '1', PYTHONIOENCODING: 'utf-8' },
      })
    } catch (error) {
      reject(Object.assign(new Error(`cannot start ${command[0]}: ${error.message}`), { kind: 'spawn' }))
      return
    }

    const out = []
    const err = []
    let outBytes = 0
    let errBytes = 0
    let settled = false
    let timer

    const cleanup = () => {
      clearTimeout(timer)
      signal?.removeEventListener?.('abort', onAbort)
    }
    const finish = (error, value) => {
      if (settled) return
      settled = true
      cleanup()
      if (error) reject(error)
      else resolve(value)
    }
    const kill = () => { try { child.kill() } catch { /* gone */ } }
    const onAbort = () => { kill(); finish(aborted()) }

    signal?.addEventListener?.('abort', onAbort, { once: true })
    timer = setTimeout(() => {
      kill()
      finish(new BrepBackendError('TIMEOUT', `brep backend exceeded ${PROCESS_TIMEOUT_MS / 1000} s`, 'Try a simpler shape, fewer edges, a smaller fillet radius, or a Boolean of smaller parts.'))
    }, PROCESS_TIMEOUT_MS)

    child.on('error', (error) => {
      finish(Object.assign(new Error(`cannot start ${command[0]}: ${error.message}`), { kind: 'spawn' }))
    })
    child.stdout.on('data', (chunk) => {
      outBytes += chunk.length
      if (outBytes > MAX_STDOUT_BYTES) {
        kill()
        finish(new BrepBackendError('BACKEND_OVERFLOW', 'brep response exceeded 2 MiB', 'Ask for a smaller inspect limit (e.g. limit:30).'))
        return
      }
      out.push(chunk)
    })
    child.stderr.on('data', (chunk) => {
      if (errBytes >= MAX_STDERR_BYTES) return
      const room = MAX_STDERR_BYTES - errBytes
      err.push(chunk.subarray(0, room))
      errBytes += Math.min(chunk.length, room)
    })
    child.on('close', (code, signalName) => {
      if (settled) return
      finish(null, {
        code,
        signal: signalName,
        stdout: Buffer.concat(out).toString('utf8'),
        stderr: Buffer.concat(err).toString('utf8'),
      })
    })
    child.stdin.on('error', () => { /* exited before consuming stdin */ })
    if (signal?.aborted) { onAbort(); return }
    child.stdin.end(JSON.stringify(payload), 'utf8')
  })
}

function parseSentinelledOutput(stdout) {
  const lines = stdout.split(/\r?\n/)
  for (let index = lines.length - 1; index >= 0; index -= 1) {
    const at = lines[index].indexOf(SENTINEL)
    if (at < 0) continue
    try {
      return JSON.parse(lines[index].slice(at + SENTINEL.length))
    } catch {
      // continue looking for a complete sentinel line
    }
  }
  return null
}

export async function runBrepWorker(payload, { signal } = {}) {
  let lastSpawn
  let lastFailure
  let lastUnavailable
  for (const command of candidates()) {
    let run
    try {
      run = await runOnce(command, payload, signal)
    } catch (error) {
      if (error?.kind === 'spawn') { lastSpawn = error; continue }
      if (error?.kind === 'aborted') throw new BrepBackendError('ABORTED', 'brep request was aborted')
      if (error instanceof BrepBackendError) throw error
      throw new BrepBackendError('BACKEND_ERROR', error?.message ?? String(error))
    }
    if (run.code !== 0) {
      const detail = (run.stderr || run.stdout || '').trim().slice(0, 700)
      lastFailure = new BrepBackendError('BACKEND_FAILED', `OCP worker exited ${run.code ?? `with signal ${run.signal}`}${detail ? `: ${detail}` : ''}`, 'Check that Python can import OCP/OpenCASCADE; run the worker directly to see the traceback.')
      continue
    }
    const response = parseSentinelledOutput(run.stdout)
    if (response !== null) {
      // A Python that starts but cannot import OCP answers BACKEND_UNAVAILABLE.
      // Treat that like a failed candidate and try the remaining interpreters.
      if (response.ok === false && response.error?.code === 'BACKEND_UNAVAILABLE') {
        lastUnavailable = response
        continue
      }
      return response
    }
    const detail = (run.stderr || run.stdout || '').trim().slice(0, 700)
    lastFailure = new BrepBackendError('BACKEND_BAD_OUTPUT', `OCP worker returned unreadable output${detail ? `: ${detail}` : ''}`, 'The worker must end with the DSH_BREP sentinel line.')
  }
  if (lastFailure) throw lastFailure
  if (lastUnavailable) return lastUnavailable
  throw new BrepBackendError(
    'BACKEND_UNAVAILABLE',
    `Could not start Python (${lastSpawn?.message ?? 'no interpreter found'})`,
    'Install Python 3 with OCP (OpenCASCADE), or set DSH_BREP_PYTHON to the interpreter path.',
  )
}
