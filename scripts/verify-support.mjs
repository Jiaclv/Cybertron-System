// 浏览器验收（verify-ui.mjs）和 dev 冒烟（smoke-dev.mjs）共用的一小段。
//
// 就绪判定只能看到"某个端口上来应答的进程"，分不清它是不是脚本自己拉起的那个。端口被别的服务占着时
// （例如 npm run dev：Vite 占 7100 并把 /api 代理到 8765 上读 .env、连正式库的开发后端），脚本自己拉起的进程绑不上端口
// 会退出，而就绪判定照样通过，之后的操作就落到了别人的服务上。所以这里做两件事：
//   1. 启动之前确认端口上没有服务在监听；
//   2. 启动之后自己拉起的进程一旦退出（或者根本没能启动）就立刻判失败，不再去等端口上的应答。
import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import net from 'node:net'

/** 端口上已经有服务在监听就直接失败。只有连接被明确拒绝（ECONNREFUSED）才算端口是空的；超时或别的错误都按"被占用"处理。 */
export async function assertPortFree(port, what) {
  const occupied = await new Promise(resolve => {
    const probe = net.connect({ port, host: '127.0.0.1' })
    const finish = value => { probe.destroy(); resolve(value) }
    probe.setTimeout(3000)
    probe.once('connect', () => finish(true))
    probe.once('error', error => finish(error.code !== 'ECONNREFUSED'))
    probe.once('timeout', () => finish(true))
  })
  assert.equal(
    occupied, false,
    `${what}: port ${port} already has a service listening on it. Stop that service first (for example npm run dev, whose Vite uses port 7100 `
    + 'and proxies /api to the dev backend on 8765 that reads .env); otherwise this check would run against that service.',
  )
}

/**
 * 等端口空出来再用（最多约 10 秒）。Windows 上进程被结束后端口要过一小会儿才释放：紧接着重启后端的话，
 * assertPortFree 会把还没释放的端口误判成"被别的服务占着"。超时后把最后一次的报错原样抛出。
 */
export async function waitPortFree(port, what, timeoutMs = 10000, intervalMs = 200) {
  const deadline = Date.now() + timeoutMs
  for (;;) {
    try {
      await assertPortFree(port, what)
      return
    } catch (error) {
      if (Date.now() >= deadline) throw error
    }
    await new Promise(resolve => setTimeout(resolve, intervalMs))
  }
}

/** 结束脚本自己拉起的进程并等它退出（最多 timeoutMs 毫秒）。只对传进来的这个子进程动手，不按名字或端口去找别的进程。 */
export async function stopChild(child, timeoutMs = 5000) {
  if (child.exitCode !== null || child.signalCode !== null) return
  const exited = new Promise(resolve => child.once('exit', resolve))
  child.kill()
  await Promise.race([exited, new Promise(resolve => setTimeout(resolve, timeoutMs))])
}

/** 记录子进程的输出，以及它是否已经退出或没能启动。就绪判定每一轮都要看它：进程没了就不能再等端口上的应答。 */
export function watch(child) {
  const state = { logs: '', exit: null, error: null }
  child.stdout.on('data', chunk => { state.logs += chunk })
  child.stderr.on('data', chunk => { state.logs += chunk })
  child.on('exit', (code, signal) => { state.exit = { code, signal } })
  child.on('error', error => { state.error = error.message })
  return state
}

/** 脚本自己拉起的进程还在运行。 */
export function isRunning(state) {
  return state.exit === null && state.error === null
}

function whyItStopped(state, port) {
  return `exit: ${JSON.stringify(state.exit)}, error: ${state.error}; is port ${port} free?`
}

/** 拉起验收用的后端并等它就绪。端口被占、或者进程在就绪之前退出，都在这里失败，并把后端日志带出来；没等到就绪时自己拉起的进程也会被结束掉。 */
export async function startBackend({ python, cwd, env, port, attempts = 80 }) {
  await assertPortFree(port, 'verification backend')
  const child = spawn(python, ['-m', 'uvicorn', 'server.main:app', '--host', '127.0.0.1', '--port', String(port)], {
    cwd,
    env,
    stdio: ['ignore', 'pipe', 'pipe'],
    windowsHide: true,
  })
  const state = watch(child)
  const base = `http://127.0.0.1:${port}`
  let ready = false
  for (let attempt = 0; attempt < attempts && isRunning(state); attempt += 1) {
    try {
      const response = await fetch(`${base}/api/health`)
      if (response.ok) { ready = true; break }
    } catch { /* service is starting */ }
    await new Promise(resolve => setTimeout(resolve, 250))
  }
  const started = ready && isRunning(state)
  const reason = whyItStopped(state, port)
  if (!started) {
    // 没等到就绪时进程可能还活着（例如启动得比预期慢）：先结束它再报错，不给下一次验收留一个占着端口的旧后端。
    const exited = new Promise(resolve => child.once('exit', resolve))
    child.kill()
    await Promise.race([exited, new Promise(resolve => setTimeout(resolve, 5000))])
  }
  assert.ok(started, `verification backend did not start (${reason}). Logs: ${state.logs}`)
  return { base, child, state }
}
