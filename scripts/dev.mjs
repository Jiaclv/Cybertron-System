import { spawn } from 'node:child_process'
import path from 'node:path'
import process from 'node:process'
import { fileURLToPath, pathToFileURL } from 'node:url'

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const appRoot = path.join(root, 'app')
const args = process.argv.slice(2)
const valueOf = (name, fallback) => {
  const index = args.indexOf(name)
  return index >= 0 && args[index + 1] ? args[index + 1] : fallback
}
const host = valueOf('--host', '127.0.0.1')
const port = Number(valueOf('--port', '7100'))
const python = process.platform === 'win32'
  ? path.join(root, '.venv', 'Scripts', 'python.exe')
  : path.join(root, '.venv', 'bin', 'python')

const backend = spawn(python, ['-m', 'uvicorn', 'server.main:app', '--host', '127.0.0.1', '--port', '8765'], {
  cwd: root,
  stdio: ['ignore', 'pipe', 'pipe'],
  windowsHide: true,
})
backend.stdout.on('data', chunk => process.stdout.write(`[API] ${chunk}`))
backend.stderr.on('data', chunk => process.stderr.write(`[API] ${chunk}`))

let closing = false
let vite
const shutdown = async (code = 0) => {
  if (closing) return
  closing = true
  if (vite) await vite.close()
  if (!backend.killed) backend.kill()
  process.exit(code)
}
backend.on('exit', code => {
  if (!closing && code !== 0) {
    console.error(`[API] 服务退出，退出码 ${code}`)
    shutdown(1)
  }
})
process.on('SIGINT', () => shutdown())
process.on('SIGTERM', () => shutdown())

try {
  const vitePath = pathToFileURL(path.join(appRoot, 'node_modules', 'vite', 'dist', 'node', 'index.js')).href
  const { createServer } = await import(vitePath)
  vite = await createServer({
    root: appRoot,
    configFile: path.join(appRoot, 'vite.config.ts'),
    server: { host, port, strictPort: false },
  })
  await vite.listen()
  vite.printUrls()
  console.log(`[API] http://127.0.0.1:8765 · Embedding provider 由 .env 控制`)
} catch (error) {
  console.error(error)
  await shutdown(1)
}
