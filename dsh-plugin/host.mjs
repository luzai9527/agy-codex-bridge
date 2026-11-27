// DSH Desktop 0.2.2+ Cordis plugin: tri-bridge-bootstrap (Host half)
// Exposes strictly-local, owner-authenticated HTTP endpoints for DSH frontend UI
// entries ("新增三端项目", "新建三端联调会话", "补齐并绑定 Codex + AGY") to
// asynchronously trigger `bridge.py bootstrap` without modifying DSH core.

import { spawn } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { existsSync, readFileSync, realpathSync, statSync } from 'node:fs';
import { homedir } from 'node:os';
import { dirname, isAbsolute, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

export const name = 'tri-bridge-bootstrap';
export const inject = ['connection', 'workspaceRegistry', 'agents', 'sessionController'];

export const ROUTE_PREFIX = '/api/tri-bridge-bootstrap';
const DEFAULT_PYTHON = '/usr/bin/python3';
const LOCAL_BRIDGE_SCRIPT = resolve(dirname(fileURLToPath(import.meta.url)), '..', 'scripts', 'bridge.py');
const SKILL_BRIDGE_SCRIPT = join(homedir(), '.gemini', 'config', 'skills', 'agy-codex-bridge', 'scripts', 'bridge.py');
const DEFAULT_BRIDGE_SCRIPT = existsSync(LOCAL_BRIDGE_SCRIPT) ? LOCAL_BRIDGE_SCRIPT : SKILL_BRIDGE_SCRIPT;
const JOB_TIMEOUT_MS = 180_000;
const MAX_OUTPUT_BYTES = 256 * 1024;
const MAX_STORED_JOBS = 50;
const MAX_SEEN_RELAY_IDS = 1000;
const MAX_RELAY_TEXT_CHARS = 200_000;
const ALLOWED_MODES = new Set(['new-project', 'new-session', 'bind-existing']);
const ALLOWED_RELAY_MODES = new Set(['auto', 'steer', 'followup']);
const ALLOWED_RELAY_PEERS = new Set(['codex', 'agy']);

function defaultBridgeHome() {
  const env = process.env.AGY_CODEX_BRIDGE_HOME?.trim();
  return env ? resolve(env) : join(homedir(), '.local', 'share', 'agy-codex-bridge');
}

function responseHeaders() {
  return {
    'content-type': 'application/json; charset=utf-8',
    'cache-control': 'no-store',
    'x-content-type-options': 'nosniff',
    'cross-origin-resource-policy': 'same-origin',
  };
}

function jsonResponse(status, data) {
  return new Response(JSON.stringify(data), { status, headers: responseHeaders() });
}

function isLoopbackHostname(raw) {
  if (typeof raw !== 'string' || !raw) return false;
  const host = raw.trim().toLowerCase();
  if (host === 'localhost' || host === '::1' || host === '[::1]') return true;
  if (/^127(\.\d{1,3}){3}$/.test(host)) return true;
  return false;
}

function extractHostHeaderHostname(hostHeader) {
  if (typeof hostHeader !== 'string' || !hostHeader.trim()) return null;
  const trimmed = hostHeader.trim();
  if (trimmed.startsWith('[')) {
    const end = trimmed.indexOf(']');
    return end > 0 ? trimmed.slice(0, end + 1) : null;
  }
  return trimmed.split(':', 1)[0];
}

export function admitLocalOwner(connection, request) {
  if (!connection || typeof connection.admit !== 'function') {
    return { ok: false, status: 403, error: '未授权' };
  }
  let admission;
  try {
    admission = connection.admit({ headers: request.headers });
  } catch {
    return { ok: false, status: 403, error: '未授权' };
  }
  if (admission?.rejection) {
    return { ok: false, status: admission.rejection, error: '未授权' };
  }
  if (admission?.peer?.principal?.kind !== 'owner') {
    return { ok: false, status: 403, error: '仅本机主人可用' };
  }
  // Never allow public mobile/web proxy requests to invoke local desktop UI automation.
  if (
    request.headers.get('x-public-proxy') !== null ||
    request.headers.get('x-forwarded-for') !== null ||
    request.headers.get('x-forwarded-host') !== null ||
    request.headers.get('forwarded') !== null
  ) {
    return { ok: false, status: 403, error: '三端同步建组仅允许在 Mac 本机 DSH 桌面端触发' };
  }
  let parsedUrl;
  try {
    parsedUrl = new URL(request.url);
  } catch {
    return { ok: false, status: 400, error: '无效请求地址' };
  }
  const urlHost = parsedUrl.hostname.toLowerCase();
  const isDshInternalBridge = urlHost === 'dsh.internal';
  if (!isDshInternalBridge && !isLoopbackHostname(urlHost)) {
    return { ok: false, status: 403, error: '仅允许本机回环地址调用' };
  }
  const hostHeader = request.headers.get('host');
  if (isDshInternalBridge) {
    // DSH http-bridge builds synthetic `http://dsh.internal/...` URLs and forwards the real HTTP Host header.
    const headerHost = extractHostHeaderHostname(hostHeader);
    if (!isLoopbackHostname(headerHost)) {
      return { ok: false, status: 403, error: '仅允许本机回环 Host 调用' };
    }
  } else if (hostHeader !== null) {
    const headerHost = extractHostHeaderHostname(hostHeader);
    if (!isLoopbackHostname(headerHost)) {
      return { ok: false, status: 403, error: '仅允许本机回环 Host 调用' };
    }
  }
  return { ok: true };
}

function cleanShortString(value, maxLen = 200) {
  if (typeof value !== 'string') return null;
  const trimmed = value.trim();
  if (!trimmed || trimmed.length > maxLen) return null;
  if (/[\x00-\x1f\x7f]/.test(trimmed)) return null;
  return trimmed;
}

function canonicalDir(raw) {
  const cleaned = cleanShortString(raw, 1024);
  if (!cleaned || !isAbsolute(cleaned)) return null;
  try {
    const real = realpathSync(cleaned);
    return statSync(real).isDirectory() ? real : null;
  } catch {
    return null;
  }
}

function readGroupsSummary(homeDir) {
  const storePath = join(homeDir, 'groups.json');
  if (!existsSync(storePath)) return {};
  try {
    const parsed = JSON.parse(readFileSync(storePath, 'utf8'));
    if (parsed && typeof parsed === 'object' && parsed.groups && typeof parsed.groups === 'object') {
      return parsed.groups;
    }
  } catch {
    // Ignore transient/unreadable store for read-only status probe.
  }
  return {};
}

function summarizeGroup(rec) {
  if (!rec || typeof rec !== 'object') return null;
  return {
    group_id: rec.group_id ?? null,
    name: rec.name ?? null,
    project_path: rec.project_path ?? null,
    dsh_workspace_id: rec.dsh?.workspace_id ?? null,
    dsh_session_id: rec.dsh?.session_id ?? null,
    codex_thread_id: rec.codex?.thread_id ?? null,
    codex_permission_verified: Boolean(rec.codex?.permission_verified),
    agy_project_id: rec.agy?.project_id ?? null,
    agy_conversation_id: rec.agy?.conversation_id ?? null,
    agy_conversation_title: rec.agy?.conversation_title ?? null,
    updated_at: rec.updated_at ?? null,
  };
}

function resolveProjectContext({ workspaceRegistry, sessions, projectPath, workspaceId, sessionId }) {
  let resolvedPath = projectPath ? canonicalDir(projectPath) : null;
  let resolvedWorkspaceId = workspaceId || null;
  let resolvedName = null;

  const list = typeof workspaceRegistry?.list === 'function' ? workspaceRegistry.list() : [];
  if (Array.isArray(list)) {
    let matched = null;
    if (resolvedWorkspaceId) {
      matched = list.find((w) => w && w.workspaceId === resolvedWorkspaceId) ?? null;
    }
    if (!matched && sessionId) {
      matched = list.find((w) => Array.isArray(w?.sessionIds) && w.sessionIds.includes(sessionId)) ?? null;
    }
    if (!matched && resolvedPath) {
      matched = list.find((w) => w?.path && canonicalDir(w.path) === resolvedPath) ?? null;
    }
    if (matched) {
      if (!resolvedWorkspaceId && typeof matched.workspaceId === 'string') {
        resolvedWorkspaceId = matched.workspaceId;
      }
      if (!resolvedPath && typeof matched.path === 'string') {
        resolvedPath = canonicalDir(matched.path);
      }
      if (typeof matched.title === 'string' && matched.title.trim()) {
        resolvedName = matched.title.trim();
      }
    }
  }

  if (!resolvedPath && sessionId && typeof sessions?.get === 'function') {
    try {
      const sess = sessions.get(sessionId);
      const cwd = sess?.header?.cwd;
      if (typeof cwd === 'string') {
        resolvedPath = canonicalDir(cwd);
      }
    } catch {
      // Optional fallback only.
    }
  }

  return { projectPath: resolvedPath, workspaceId: resolvedWorkspaceId, workspaceName: resolvedName };
}

function buildBootstrapArgs({
  bridgeScript,
  homeDir,
  projectPath,
  dshSessionId,
  dshWorkspaceId,
  projectName,
  sessionTitle,
  reuseExisting,
  forceNewPeers,
}) {
  const argv = ['-B', bridgeScript, '--home', homeDir, 'bootstrap', '--project', projectPath];
  if (dshSessionId) argv.push('--dsh-session', dshSessionId);
  if (dshWorkspaceId) argv.push('--dsh-workspace', dshWorkspaceId);
  if (projectName) argv.push('--name', projectName);
  if (sessionTitle) argv.push('--session-title', sessionTitle);
  if (reuseExisting) argv.push('--reuse-existing');
  if (forceNewPeers) argv.push('--force-new-peers');
  return argv;
}

function parseJsonTail(stdoutText) {
  const trimmed = String(stdoutText || '').trim();
  if (!trimmed) return null;
  try {
    return JSON.parse(trimmed);
  } catch {
    const start = trimmed.lastIndexOf('\n{');
    if (start >= 0) {
      try {
        return JSON.parse(trimmed.slice(start + 1));
      } catch {
        return null;
      }
    }
    return null;
  }
}

export function makeTriBridgeRelayMessage({ text, fromPeer, groupId, messageId }) {
  return Object.freeze({
    id: `tri-${messageId || randomUUID()}`,
    role: 'user',
    content: Object.freeze([Object.freeze({ type: 'text', text })]),
    source: Object.freeze({
      kind: name,
      plugin: name,
      form: 'relay',
      senderPeer: fromPeer,
      groupId,
      messageId: messageId || null,
      summary: `[TRI-BRIDGE] ${fromPeer} → dsh (${groupId})`,
    }),
  });
}

export function createBootstrapRuntime({
  connection,
  workspaceRegistry,
  agents = null,
  sessionController = null,
  sessions = null,
  logger = console,
  homeDir = defaultBridgeHome(),
  pythonBin = process.env.TRI_BRIDGE_PYTHON || DEFAULT_PYTHON,
  bridgeScript = process.env.TRI_BRIDGE_SCRIPT || DEFAULT_BRIDGE_SCRIPT,
  spawnFn = spawn,
  timeoutMs = JOB_TIMEOUT_MS,
} = {}) {
  const jobs = new Map();
  const activeBySession = new Map();
  const seenRelayIds = new Set();

  function pruneJobs() {
    if (jobs.size <= MAX_STORED_JOBS) return;
    for (const [id, job] of jobs.entries()) {
      if (job.status !== 'running') {
        jobs.delete(id);
        if (jobs.size <= MAX_STORED_JOBS) break;
      }
    }
  }

  function publicJob(job) {
    if (!job) return null;
    return {
      id: job.id,
      status: job.status,
      mode: job.mode,
      projectPath: job.projectPath,
      workspaceId: job.workspaceId,
      sessionId: job.sessionId,
      startedAt: job.startedAt,
      finishedAt: job.finishedAt,
      result: job.result,
      error: job.error,
    };
  }

  function startJob({ mode, projectPath, workspaceId, sessionId, projectName, sessionTitle, reuseExisting, forceNewPeers }) {
    if (sessionId && activeBySession.has(sessionId)) {
      const existing = jobs.get(activeBySession.get(sessionId));
      if (existing && existing.status === 'running') {
        return { job: existing, deduplicated: true };
      }
    }

    const id = randomUUID();
    const job = {
      id,
      status: 'running',
      mode,
      projectPath,
      workspaceId,
      sessionId,
      startedAt: new Date().toISOString(),
      finishedAt: null,
      result: null,
      error: null,
    };
    jobs.set(id, job);
    if (sessionId) activeBySession.set(sessionId, id);
    pruneJobs();

    const argv = buildBootstrapArgs({
      bridgeScript,
      homeDir,
      projectPath,
      dshSessionId: sessionId,
      dshWorkspaceId: workspaceId,
      projectName,
      sessionTitle,
      reuseExisting,
      forceNewPeers,
    });

    const basePath = process.env.PATH || '/usr/bin:/bin:/usr/sbin:/sbin';
    const extraBins = [join(homedir(), '.local', 'bin'), '/opt/homebrew/bin', '/usr/local/bin'];
    const mergedPath = [...extraBins, ...basePath.split(':').filter(Boolean)]
      .filter((v, idx, arr) => arr.indexOf(v) === idx)
      .join(':');

    let child;
    try {
      child = spawnFn(pythonBin, argv, {
        cwd: projectPath,
        env: { ...process.env, PATH: mergedPath, AGY_CODEX_BRIDGE_HOME: homeDir },
        stdio: ['ignore', 'pipe', 'pipe'],
      });
    } catch (err) {
      job.status = 'failed';
      job.finishedAt = new Date().toISOString();
      job.error = `启动三端建组失败：${err?.message || String(err)}`;
      if (sessionId && activeBySession.get(sessionId) === id) activeBySession.delete(sessionId);
      return { job, deduplicated: false };
    }

    let stdout = '';
    let stderr = '';
    let settled = false;

    const finish = (status, { result = null, error = null }) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      job.status = status;
      job.finishedAt = new Date().toISOString();
      job.result = result;
      job.error = error;
      if (sessionId && activeBySession.get(sessionId) === id) {
        activeBySession.delete(sessionId);
      }
    };

    const timer = setTimeout(() => {
      try {
        child.kill('SIGTERM');
      } catch {
        // Ignore kill error.
      }
      finish('failed', { error: `三端同步建组超时（>${Math.round(timeoutMs / 1000)}s），已保留已完成部分，可稍后重试补齐` });
    }, timeoutMs);
    if (typeof timer.unref === 'function') timer.unref();

    child.stdout?.on('data', (chunk) => {
      if (stdout.length < MAX_OUTPUT_BYTES) {
        stdout += String(chunk).slice(0, MAX_OUTPUT_BYTES - stdout.length);
      }
    });
    child.stderr?.on('data', (chunk) => {
      if (stderr.length < MAX_OUTPUT_BYTES) {
        stderr += String(chunk).slice(0, MAX_OUTPUT_BYTES - stderr.length);
      }
    });
    child.on('error', (err) => {
      logger?.warn?.(`[tri-bridge-bootstrap] job ${id} spawn error: ${err?.message || err}`);
      finish('failed', { error: `三端建组进程异常：${err?.message || String(err)}` });
    });
    child.on('close', (code) => {
      const parsed = parseJsonTail(stdout);
      if (code === 0 && parsed && parsed.ok === true) {
        finish('succeeded', { result: parsed });
        return;
      }
      const errText =
        (parsed && typeof parsed.error === 'string' && parsed.error) ||
        stderr.trim().split('\n').slice(-4).join(' | ') ||
        stdout.trim().slice(-400) ||
        `退出码 ${code}`;
      logger?.warn?.(`[tri-bridge-bootstrap] job ${id} failed (code=${code}): ${errText}`);
      finish('failed', { error: errText.slice(0, 600) });
    });

    return { job, deduplicated: false };
  }

  async function handleHealth(request) {
    const auth = admitLocalOwner(connection, request);
    if (!auth.ok) return jsonResponse(auth.status, { ok: false, error: auth.error });
    const activeJobs = [...jobs.values()].filter((j) => j.status === 'running').length;
    return jsonResponse(200, {
      ok: true,
      plugin: name,
      bridgeScriptExists: existsSync(bridgeScript),
      relayAvailable: Boolean(agents && sessionController),
      activeJobs,
    });
  }

  async function handleStatus(request) {
    const auth = admitLocalOwner(connection, request);
    if (!auth.ok) return jsonResponse(auth.status, { ok: false, error: auth.error });
    const url = new URL(request.url);
    const sessionId = cleanShortString(url.searchParams.get('sessionId') || '', 128);
    if (!sessionId) {
      return jsonResponse(400, { ok: false, error: '缺少 sessionId 参数' });
    }
    const groups = readGroupsSummary(homeDir);
    let found = null;
    for (const rec of Object.values(groups)) {
      if (rec?.dsh?.session_id === sessionId) {
        found = summarizeGroup(rec);
        break;
      }
    }
    const runningJobId = activeBySession.get(sessionId) || null;
    const runningJob = runningJobId ? publicJob(jobs.get(runningJobId)) : null;
    return jsonResponse(200, {
      ok: true,
      bound: Boolean(found && found.codex_thread_id && found.agy_conversation_id),
      group: found,
      activeJob: runningJob && runningJob.status === 'running' ? runningJob : null,
    });
  }

  async function handleStart(request) {
    const auth = admitLocalOwner(connection, request);
    if (!auth.ok) return jsonResponse(auth.status, { ok: false, error: auth.error });
    if (!existsSync(bridgeScript)) {
      return jsonResponse(503, { ok: false, error: `未找到 bridge.py：${bridgeScript}` });
    }
    let body;
    try {
      body = await request.json();
    } catch {
      return jsonResponse(400, { ok: false, error: '请求体必须为合法 JSON' });
    }
    if (!body || typeof body !== 'object' || Array.isArray(body)) {
      return jsonResponse(400, { ok: false, error: '请求体必须为 JSON 对象' });
    }
    const mode = cleanShortString(body.mode || 'bind-existing', 32);
    if (!mode || !ALLOWED_MODES.has(mode)) {
      return jsonResponse(400, { ok: false, error: `不支持的模式：${String(body.mode)}` });
    }
    const sessionId = cleanShortString(body.sessionId || '', 128);
    if (!sessionId) {
      return jsonResponse(400, { ok: false, error: '缺少有效的 DSH sessionId' });
    }
    const workspaceId = cleanShortString(body.workspaceId || '', 128);
    const rawProjectPath = cleanShortString(body.projectPath || '', 1024);
    const resolved = resolveProjectContext({
      workspaceRegistry,
      sessions,
      projectPath: rawProjectPath,
      workspaceId,
      sessionId,
    });
    if (!resolved.projectPath) {
      return jsonResponse(400, { ok: false, error: '无法解析或访问该项目目录，请确认路径存在且为目录' });
    }

    const projectName = cleanShortString(body.name || resolved.workspaceName || '', 120);
    const sessionTitle = cleanShortString(body.sessionTitle || '', 160);
    const reuseExisting = body.reuseExisting !== undefined ? Boolean(body.reuseExisting) : mode === 'bind-existing';
    const forceNewPeers = Boolean(body.forceNewPeers);

    const { job, deduplicated } = startJob({
      mode,
      projectPath: resolved.projectPath,
      workspaceId: resolved.workspaceId,
      sessionId,
      projectName,
      sessionTitle,
      reuseExisting,
      forceNewPeers,
    });
    return jsonResponse(202, {
      ok: true,
      deduplicated,
      jobId: job.id,
      job: publicJob(job),
    });
  }

  async function handleJob(request) {
    const auth = admitLocalOwner(connection, request);
    if (!auth.ok) return jsonResponse(auth.status, { ok: false, error: auth.error });
    const url = new URL(request.url);
    const id = cleanShortString(url.searchParams.get('id') || '', 128);
    if (!id) {
      return jsonResponse(400, { ok: false, error: '缺少 id 参数' });
    }
    const job = jobs.get(id);
    if (!job) {
      return jsonResponse(404, { ok: false, error: '任务不存在或已过期' });
    }
    return jsonResponse(200, { ok: true, job: publicJob(job) });
  }

  async function handleRelay(request) {
    const auth = admitLocalOwner(connection, request);
    if (!auth.ok) return jsonResponse(auth.status, { ok: false, error: auth.error });
    if (!agents || !sessionController) {
      return jsonResponse(503, { ok: false, error: 'DSH 原生直投服务未就绪（缺少 agents 或 sessionController）' });
    }
    let body;
    try {
      body = await request.json();
    } catch {
      return jsonResponse(400, { ok: false, error: '请求体必须为合法 JSON' });
    }
    if (!body || typeof body !== 'object' || Array.isArray(body)) {
      return jsonResponse(400, { ok: false, error: '请求体必须为 JSON 对象' });
    }
    const groupId = cleanShortString(body.groupId || '', 128);
    const sessionId = cleanShortString(body.sessionId || '', 128);
    const fromPeer = cleanShortString(body.fromPeer || '', 16);
    const messageId = cleanShortString(body.messageId || '', 128);
    const mode = cleanShortString(body.mode || 'auto', 16) || 'auto';
    const expectedCwdRaw = cleanShortString(body.expectedCwd || '', 1024);
    const text = typeof body.text === 'string' ? body.text : '';
    if (!groupId || !sessionId || !messageId) {
      return jsonResponse(400, { ok: false, error: '缺少必填字段 groupId / sessionId / messageId' });
    }
    if (!fromPeer || !ALLOWED_RELAY_PEERS.has(fromPeer)) {
      return jsonResponse(400, { ok: false, error: `不支持的来源端：${String(body.fromPeer)}` });
    }
    if (!ALLOWED_RELAY_MODES.has(mode)) {
      return jsonResponse(400, { ok: false, error: `不支持的投递模式：${String(body.mode)}` });
    }
    if (!text.trim() || text.length > MAX_RELAY_TEXT_CHARS) {
      return jsonResponse(400, { ok: false, error: '消息正文为空或超过长度上限' });
    }

    const groups = readGroupsSummary(homeDir);
    const rec = groups[groupId];
    if (!rec || typeof rec !== 'object') {
      return jsonResponse(404, { ok: false, error: `未找到协作组 ${groupId}` });
    }
    if (rec.status !== 'active') {
      return jsonResponse(409, { ok: false, error: `协作组 ${groupId} 当前状态为 ${rec.status}，非 active` });
    }
    if (rec.dsh?.session_id !== sessionId) {
      return jsonResponse(403, {
        ok: false,
        error: `硬绑定校验失败：组 ${groupId} 绑定的 DSH 会话为 ${rec.dsh?.session_id || '空'}，拒绝投递到 ${sessionId}`,
      });
    }
    const groupCwd = rec.project_path ? canonicalDir(rec.project_path) : null;
    if (expectedCwdRaw) {
      const expectedCwd = canonicalDir(expectedCwdRaw);
      if (!expectedCwd || (groupCwd && expectedCwd !== groupCwd)) {
        return jsonResponse(403, {
          ok: false,
          error: `项目目录校验失败：期望 ${expectedCwdRaw}，组绑定为 ${rec.project_path || '空'}`,
        });
      }
    }

    if (seenRelayIds.has(messageId)) {
      return jsonResponse(200, {
        ok: true,
        deduplicated: true,
        transport: 'dsh-native-host-relay',
        groupId,
        sessionId,
        messageId,
      });
    }

    let agent = typeof agents.get === 'function' ? agents.get(sessionId) : null;
    let resumedCold = false;
    if (!agent) {
      if (typeof sessionController.resolveAgent !== 'function') {
        return jsonResponse(503, { ok: false, error: 'DSH sessionController.resolveAgent 不可用' });
      }
      let resolved;
      try {
        resolved = await sessionController.resolveAgent(sessionId);
      } catch (err) {
        return jsonResponse(500, {
          ok: false,
          error: `唤醒冷会话 ${sessionId} 失败：${err?.message || String(err)}`,
        });
      }
      if (!resolved || 'error' in resolved || !resolved.agent) {
        const reason = resolved?.error?.message || `无法解析会话 ${sessionId}`;
        return jsonResponse(404, { ok: false, error: reason });
      }
      agent = resolved.agent;
      resumedCold = true;
    }

    const agentCwdRaw = agent?.session?.header?.cwd;
    if (groupCwd && typeof agentCwdRaw === 'string' && agentCwdRaw) {
      const agentCwd = canonicalDir(agentCwdRaw);
      if (agentCwd && agentCwd !== groupCwd) {
        return jsonResponse(403, {
          ok: false,
          error: `DSH 会话工作目录不匹配：会话为 ${agentCwd}，协作组为 ${groupCwd}`,
        });
      }
    }

    const wasRunning = agent.status === 'running';
    const deliveryMode = mode === 'steer' || (mode === 'auto' && wasRunning) ? 'steer' : 'followup';
    const msg = makeTriBridgeRelayMessage({ text, fromPeer, groupId, messageId });
    try {
      if (deliveryMode === 'steer') {
        if (typeof agent.steer !== 'function') {
          throw new Error('目标 DSH Agent 不支持 steer()');
        }
        agent.steer(msg);
      } else {
        if (typeof agent.followup !== 'function') {
          throw new Error('目标 DSH Agent 不支持 followup()');
        }
        agent.followup(msg);
      }
    } catch (err) {
      return jsonResponse(409, {
        ok: false,
        error: `投递到 DSH 会话 ${sessionId} 失败：${err?.message || String(err)}`,
      });
    }

    seenRelayIds.add(messageId);
    if (seenRelayIds.size > MAX_SEEN_RELAY_IDS) {
      const oldest = seenRelayIds.values().next().value;
      if (oldest !== undefined) seenRelayIds.delete(oldest);
    }

    return jsonResponse(200, {
      ok: true,
      deduplicated: false,
      transport: 'dsh-native-host-relay',
      deliveryMode,
      wasRunning,
      resumedCold,
      groupId,
      sessionId,
      messageId,
    });
  }

  const routes = [
    { path: `${ROUTE_PREFIX}/health`, methods: ['GET'], requestBody: 'buffered', fetch: handleHealth },
    { path: `${ROUTE_PREFIX}/status`, methods: ['GET'], requestBody: 'buffered', fetch: handleStatus },
    { path: `${ROUTE_PREFIX}/start`, methods: ['POST'], requestBody: 'buffered', fetch: handleStart },
    { path: `${ROUTE_PREFIX}/job`, methods: ['GET'], requestBody: 'buffered', fetch: handleJob },
    { path: `${ROUTE_PREFIX}/relay`, methods: ['POST'], requestBody: 'buffered', fetch: handleRelay },
  ];

  const hasActiveBootstrapJob = (dshSessionId) => {
    if (!dshSessionId) return false;
    const jid = activeBySession.get(dshSessionId);
    if (!jid) return false;
    const job = jobs.get(jid);
    return Boolean(job && job.status === 'running');
  };

  return { routes, jobs, hasActiveBootstrapJob };
}

export function resolveRootSessionId(agent, sessions = null) {
  let curId = agent?.id || agent?.session?.header?.id || null;
  let parentId = agent?.session?.header?.parentSession || null;
  const isSubagent = Boolean(parentId || agent?.session?.header?.origin === 'subagent');
  const seen = new Set();
  if (curId) seen.add(curId);
  let depth = 0;
  while (typeof parentId === 'string' && parentId.length > 0 && !seen.has(parentId) && depth < 8) {
    seen.add(parentId);
    curId = parentId;
    depth += 1;
    let nextParent = null;
    if (typeof sessions?.get === 'function') {
      try {
        nextParent = sessions.get(curId)?.header?.parentSession || null;
      } catch {
        nextParent = null;
      }
    }
    parentId = nextParent;
  }
  return { rootSessionId: curId, isSubagent };
}

export function findActiveGroupForDshSession(homeDir, dshSessionId) {
  if (!dshSessionId) return null;
  const groups = readGroupsSummary(homeDir);
  for (const rec of Object.values(groups)) {
    if (rec && rec.status !== 'archived' && rec.dsh?.session_id === dshSessionId) {
      return summarizeGroup(rec);
    }
  }
  return null;
}

function shellQuote(raw) {
  const s = String(raw || '');
  return `'${s.replace(/'/g, `'\\''`)}'`;
}

export function renderTriBridgeBinding({
  group,
  bootstrapping = false,
  rootSessionId,
  isSubagent = false,
  bridgeScript = DEFAULT_BRIDGE_SCRIPT,
}) {
  if (group && group.group_id) {
    const gid = group.group_id;
    const missingCodex = !group.codex_thread_id;
    const missingAgy = !group.agy_conversation_id;
    const needsRepair = missingCodex || missingAgy;
    const repairCmd = needsRepair
      ? `/usr/bin/python3 -B ${bridgeScript} bootstrap --project ${shellQuote(group.project_path || '')} --dsh-session ${rootSessionId} --group-id ${gid}`
      : null;
    const sendToAgy = isSubagent
      ? `/usr/bin/python3 -B ${bridgeScript} send ${gid} --from dsh --to agy --hop 1 --message-file <path>`
      : `/usr/bin/python3 -B ${bridgeScript} send ${gid} --from dsh --to agy --hop 1 <<'EOF'\n<消息正文>\nEOF`;
    const sendToCodex = isSubagent
      ? `/usr/bin/python3 -B ${bridgeScript} send ${gid} --from dsh --to codex --hop 1 --message-file <path>`
      : `/usr/bin/python3 -B ${bridgeScript} send ${gid} --from dsh --to codex --hop 1 <<'EOF'\n<消息正文>\nEOF`;
    const baseTip = isSubagent
      ? `HARD_RULE: 当前子代理继承根会话（${rootSessionId}）绑定的协作组 ${gid}。无需翻找 groups.json，严禁向其他 group_id 发消息或改绑。新发消息统一从 --hop 1 起跳（默认上限 12 跳）。`
      : `HARD_RULE: 当前 DSH 会话已绑定协作组 ${gid}。如需发消息给已绑定的 Codex 或 AGY，请直接使用下方命令（支持 bash <<'EOF' 或 --message-file），不要翻找 groups.json 或操作其他 group_id；怎么分工完全由用户决定。每次发起新一轮派活请从 --hop 1 起跳（默认上限 12 跳）。`;
    const repairTip = needsRepair
      ? ` 注意：当前仍有未就绪端（${[missingCodex ? 'Codex' : null, missingAgy ? 'AGY' : null].filter(Boolean).join(' + ')} 为 pending），禁止自行猜测或用 takeover 强绑旧会话；如需立即补齐并新建会话，直接执行 repair_cmd。`
      : '';
    const lines = [
      '<agy_codex_bridge_binding>',
      'schema: agy-codex-bridge.binding.v1',
      'binding_status: locked',
      `scope: ${isSubagent ? 'subagent_inherited' : 'root_session'}`,
      `group_id: ${gid}`,
      `project_path: ${group.project_path || ''}`,
      `dsh_session_id: ${rootSessionId}`,
      `codex_thread_id: ${group.codex_thread_id || 'pending'}`,
      `agy_conversation_id: ${group.agy_conversation_id || 'pending'}`,
      `send_to_agy: ${sendToAgy}`,
      `send_to_codex: ${sendToCodex}`,
      `check_cmd: /usr/bin/python3 -B ${bridgeScript} check ${gid}`,
    ];
    if (repairCmd) lines.push(`repair_cmd: ${repairCmd}`);
    lines.push(`${baseTip}${repairTip}`);
    lines.push('</agy_codex_bridge_binding>');
    return lines.join('\n');
  }
  if (bootstrapping) {
    return [
      '<agy_codex_bridge_binding>',
      'schema: agy-codex-bridge.binding.v1',
      'binding_status: bootstrapping',
      `scope: ${isSubagent ? 'subagent_inherited' : 'root_session'}`,
      `dsh_session_id: ${rootSessionId}`,
      'HARD_RULE: 当前 DSH 会话的三端协作组正在后台同步初始化（Codex + AGY 建组中，数秒内完成）。严禁去翻找或借用同目录的其他旧协作组，请等待建组完成通知。',
      '</agy_codex_bridge_binding>',
    ].join('\n');
  }
  return null;
}

export function makeTriBridgeBindingMessage(text, summary) {
  return Object.freeze({
    id: randomUUID(),
    role: 'user',
    content: Object.freeze([Object.freeze({ type: 'text', text })]),
    source: Object.freeze({
      kind: name,
      plugin: name,
      form: 'notice',
      summary: summary || 'tri-bridge-binding',
    }),
  });
}

export function createTriBridgeBindingInjector({
  sessions = null,
  homeDir = defaultBridgeHome(),
  bridgeScript = process.env.TRI_BRIDGE_SCRIPT || DEFAULT_BRIDGE_SCRIPT,
  hasActiveBootstrapJob = () => false,
} = {}) {
  const seenSignature = new Map();

  async function onPreStep({ agent, signal }, next) {
    const decision = await next();
    if (!decision || decision.kind === 'reject' || signal?.aborted) return decision;
    const agentId = agent?.id;
    if (!agentId) return decision;
    const { rootSessionId, isSubagent } = resolveRootSessionId(agent, sessions);
    if (!rootSessionId) return decision;

    const group = findActiveGroupForDshSession(homeDir, rootSessionId);
    const bootstrapping = !group && Boolean(hasActiveBootstrapJob(rootSessionId));
    if (!group && !bootstrapping) return decision;

    const sig = group
      ? `locked:${group.group_id}:${group.codex_thread_id || ''}:${group.agy_conversation_id || ''}`
      : `bootstrapping:${rootSessionId}`;
    if (seenSignature.get(agentId) === sig) return decision;
    seenSignature.set(agentId, sig);

    const text = renderTriBridgeBinding({ group, bootstrapping, rootSessionId, isSubagent, bridgeScript });
    if (!text) return decision;
    const msg = makeTriBridgeBindingMessage(text, group ? `tri-bridge:${group.group_id}` : 'tri-bridge:bootstrapping');
    return {
      ...decision,
      messages: [...(Array.isArray(decision.messages) ? decision.messages : []), msg],
    };
  }

  function onDisposed({ agent }) {
    if (agent?.id) seenSignature.delete(agent.id);
  }

  return { onPreStep, onDisposed, seenSignature };
}

const PLACEHOLDER_TITLE_EXACT = new Set([
  '新会话',
  '新建对话',
  '未命名会话',
  'new chat',
  'new session',
  'untitled',
  'untitled chat',
]);

export function isPlaceholderTitle(title) {
  if (typeof title !== 'string') return true;
  const cleaned = title.trim().replace(/\s+/g, ' ');
  if (!cleaned) return true;
  const lowered = cleaned.toLowerCase();
  if (PLACEHOLDER_TITLE_EXACT.has(lowered)) return true;
  if (cleaned.endsWith('· 三端联调')) return true;
  if (lowered.startsWith('tri-bridge')) return true;
  if (cleaned.includes('三端协作初始化') || cleaned.includes('建组确认')) return true;
  return false;
}

export function createTitleSyncHandler({
  homeDir = defaultBridgeHome(),
  pythonBin = process.env.TRI_BRIDGE_PYTHON || DEFAULT_PYTHON,
  bridgeScript = process.env.TRI_BRIDGE_SCRIPT || DEFAULT_BRIDGE_SCRIPT,
  spawnFn = spawn,
  logger = console,
  timeoutMs = 15_000,
} = {}) {
  const lastSynced = new Map();

  function onSessionEvent(session, event) {
    if (!event || event.type !== 'session/title') return null;
    const header = session?.header;
    if (header?.origin === 'subagent' || (typeof header?.parentSession === 'string' && header.parentSession.length > 0)) {
      return null;
    }
    const sessionId = cleanShortString(session?.id || header?.id || '', 128);
    const rawTitle = cleanShortString(event?.data?.title || '', 160);
    if (!sessionId || !rawTitle || isPlaceholderTitle(rawTitle)) return null;
    const title = rawTitle.replace(/\s+/g, ' ');

    const group = findActiveGroupForDshSession(homeDir, sessionId);
    if (!group || !group.group_id) return null;
    if (lastSynced.get(group.group_id) === title) return null;
    if (!existsSync(bridgeScript)) return null;

    lastSynced.set(group.group_id, title);
    const argv = ['-B', bridgeScript, '--home', homeDir, 'sync-title', group.group_id, '--title', title, '--role', 'codex'];
    let child;
    try {
      child = spawnFn(pythonBin, argv, {
        env: { ...process.env, AGY_CODEX_BRIDGE_HOME: homeDir },
        stdio: ['ignore', 'ignore', 'pipe'],
      });
    } catch (err) {
      logger?.warn?.(`[tri-bridge-bootstrap] sync-title spawn failed for ${group.group_id}: ${err?.message || err}`);
      return null;
    }
    let stderr = '';
    child?.stderr?.on?.('data', (chunk) => {
      if (stderr.length < 1024) stderr += String(chunk).slice(0, 1024 - stderr.length);
    });
    const timer = setTimeout(() => {
      try {
        child?.kill?.('SIGTERM');
      } catch {
        // Ignore kill failure.
      }
    }, timeoutMs);
    if (typeof timer.unref === 'function') timer.unref();
    child?.on?.('error', (err) => {
      clearTimeout(timer);
      logger?.warn?.(`[tri-bridge-bootstrap] sync-title error for ${group.group_id}: ${err?.message || err}`);
    });
    child?.on?.('close', (code) => {
      clearTimeout(timer);
      if (code !== 0) {
        logger?.warn?.(`[tri-bridge-bootstrap] sync-title failed (${code}) for ${group.group_id}: ${stderr.trim()}`);
      }
    });
    return { triggered: true, groupId: group.group_id, title };
  }

  return { onSessionEvent, lastSynced };
}

export function apply(ctx) {
  const sessions = typeof ctx.get === 'function' ? ctx.get('sessions') : null;
  const runtime = createBootstrapRuntime({
    connection: ctx.connection,
    workspaceRegistry: ctx.workspaceRegistry,
    agents: ctx.agents,
    sessionController: ctx.sessionController,
    sessions,
    logger: ctx.logger ?? console,
  });
  for (const route of runtime.routes) {
    ctx.effect(
      () => ctx.connection.fetch.register(route),
      `tri-bridge-bootstrap: ${route.path}`,
    );
  }
  const injector = createTriBridgeBindingInjector({
    sessions,
    hasActiveBootstrapJob: runtime.hasActiveBootstrapJob,
  });
  const titleSync = createTitleSyncHandler();
  ctx.on('agent/pre-step', (payload, next) => injector.onPreStep(payload, next), { global: true });
  ctx.on('agent/disposed', (payload) => injector.onDisposed(payload), { global: true });
  ctx.on('session/event', (session, event) => titleSync.onSessionEvent(session, event), { global: true });
}
