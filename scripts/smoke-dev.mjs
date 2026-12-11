import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import path from 'node:path'
import process from 'node:process'
import { fileURLToPath } from 'node:url'
import fs from 'node:fs/promises'
import { assertPortFree, isRunning, watch } from './verify-support.mjs'

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const webPort = 7199
const apiPort = 8765 // dev.mjs 固定让后端监听 8765，Vite 监听传入的端口并把 /api 代理过去
// 冒烟检查必须离线、可重复：后端不读 .env（配置文件指向一个不存在的路径），也不继承调用方 shell 里的模型与向量配置。
const envFile = path.join(root, 'verification', '.env.offline-verification')
assert.equal(await fs.stat(envFile).then(() => true, () => false), false, `${envFile} exists: the smoke check would load it as configuration`)
// 两个端口上都不能已经有服务：否则 dev.mjs 自己的后端绑不上端口会退出，而就绪判定看到的是别人的服务（可能是读 .env、连正式库的开发后端）。
await assertPortFree(webPort, 'web port of npm run dev')
await assertPortFree(apiPort, 'API port of npm run dev')
const offlineEnv = Object.fromEntries(Object.entries(process.env).filter(([key]) => !/^CYBERTRON_(LLM|EMBEDDING)_/i.test(key)))
const child = spawn(process.execPath, ['scripts/dev.mjs', '--host', '127.0.0.1', '--port', String(webPort)], {
  cwd: root,
  // dev.mjs 原样把环境传给后端，所以这里设置的配置文件路径和数据库路径对前后端都生效。
  env: { ...offlineEnv, CYBERTRON_ENV_FILE: envFile, CYBERTRON_DB_PATH: path.join(root, 'verification', 'dev-smoke.db') },
  stdio: ['ignore', 'pipe', 'pipe'],
  windowsHide: true,
})
const state = watch(child)
const base = `http://127.0.0.1:${webPort}`
try {
  let ready = false
  for (let attempt = 0; attempt < 80 && isRunning(state); attempt += 1) {
    try {
      const [web, api] = await Promise.all([fetch(`${base}/`), fetch(`${base}/api/health`)])
      if (web.ok && api.ok && (await web.text()).includes('赛博坦')) { ready = true; break }
    } catch { /* starting */ }
    await new Promise(resolve => setTimeout(resolve, 250))
  }
  assert.ok(ready && isRunning(state), `npm dev entry did not start (exit: ${JSON.stringify(state.exit)}, error: ${state.error}; are ports ${webPort} and ${apiPort} free?). Logs: ${state.logs}`)
  const llm = await (await fetch(`${base}/api/settings/llm`)).json()
  assert.ok(isRunning(state), `npm run dev exited right after startup. Logs: ${state.logs}`)
  assert.equal(llm.configured, false, `npm run dev must stay offline during the smoke check, but it reports a configured LLM: ${llm.model}`)
  console.log('PASS: npm run dev accepts forwarded host/port, serves frontend and local API together')
  console.log('PASS: backend reads no .env and inherits no model configuration (LLM reported unconfigured)')
} finally {
  const exited = new Promise(resolve => child.once('exit', resolve))
  child.kill()
  await Promise.race([exited, new Promise(resolve => setTimeout(resolve, 5000))])
}
