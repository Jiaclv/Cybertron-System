import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import path from 'node:path'
import process from 'node:process'
import { fileURLToPath } from 'node:url'

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const child = spawn(process.execPath, ['scripts/dev.mjs', '--host', '127.0.0.1', '--port', '7199'], {
  cwd: root,
  env: { ...process.env, CYBERTRON_DB_PATH: path.join(root, 'verification', 'dev-smoke.db') },
  stdio: ['ignore', 'pipe', 'pipe'],
  windowsHide: true,
})
let logs = ''
child.stdout.on('data', chunk => { logs += chunk })
child.stderr.on('data', chunk => { logs += chunk })
try {
  let ready = false
  for (let attempt = 0; attempt < 80; attempt += 1) {
    try {
      const [web, api] = await Promise.all([fetch('http://127.0.0.1:7199/'), fetch('http://127.0.0.1:7199/api/health')])
      if (web.ok && api.ok && (await web.text()).includes('赛博坦')) { ready = true; break }
    } catch { /* starting */ }
    await new Promise(resolve => setTimeout(resolve, 250))
  }
  assert.ok(ready, `npm dev entry did not start: ${logs}`)
  console.log('PASS: npm run dev accepts forwarded host/port, serves frontend and local API together')
} finally {
  const exited = new Promise(resolve => child.once('exit', resolve))
  child.kill()
  await Promise.race([exited, new Promise(resolve => setTimeout(resolve, 5000))])
}
