#!/usr/bin/env node
// Thin CLI wrapper around MissedByAI's stateless MCP endpoint (/api/mcp).
// Zero dependencies; stays automatically in sync with all server-side tools.
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const DEFAULT_URL = 'https://missedbyai.com/api/mcp';
const DEFAULT_REQUEST_TIMEOUT_MS = 30_000;
const WAIT_REQUEST_TIMEOUT_MS = 15_000;
const WAIT_MAX_CONSECUTIVE_ERRORS = 4;
const MAX_TIMEOUT_SECONDS = 86_400; // 24h cap (well within 32-bit timer limit)
const TERMINAL_SCAN_STATUSES = new Set(['awaiting_review', 'done', 'failed', 'canceled']);
const VALID_WAIT_KINDS = new Set(['peek', 'draft', 'audit', 'retest']);
const VALID_WAIT_KEYS = new Set(['kind', 'timeout', 'stall', 'interval', 'requestTimeout', 'maxErrors']);

class RpcError extends Error {
  constructor(message, { retryable = false, exitCode = 1, isTimeout = false, reason = 'fatal_error' } = {}) {
    super(message);
    this.name = 'RpcError';
    this.retryable = retryable;
    this.exitCode = exitCode;
    this.isTimeout = isTimeout;
    this.reason = reason;
  }
}

function readEnvFileKey(filePath) {
  try {
    if (!fs.existsSync(filePath)) return null;
    const text = fs.readFileSync(filePath, 'utf8');
    for (const raw of text.split(/\r?\n/)) {
      const line = raw.trim();
      if (!line || line.startsWith('#')) continue;
      const m = line.match(/^(?:export\s+)?(MISSEDBYAI_TOKEN|MISSEDBYAI_KEY)\s*=\s*(.+)$/);
      if (!m) continue;
      let rawVal = m[2].trim();
      let val;
      if (rawVal.startsWith('"') || rawVal.startsWith("'")) {
        const q = rawVal[0];
        const end = rawVal.indexOf(q, 1);
        val = end > 0 ? rawVal.slice(1, end) : rawVal.slice(1);
      } else {
        val = rawVal.replace(/\s+#.*$/, '').trim();
      }
      if (val.startsWith('mba_')) return val;
    }
  } catch {
    // ignore unreadable files
  }
  return null;
}

function resolveToken() {
  // 1. Project-local .env (lets a project pin a domain-scoped token even when ~/.zshrc exports a global one)
  const localEnv = readEnvFileKey(path.join(process.cwd(), '.env'));
  if (localEnv) return localEnv;
  // 2. Process environment (MISSEDBYAI_TOKEN / MISSEDBYAI_KEY)
  for (const name of ['MISSEDBYAI_TOKEN', 'MISSEDBYAI_KEY']) {
    const v = process.env[name]?.trim();
    if (v && v.startsWith('mba_')) return v;
  }
  // 3. User config file (~/.config/missedbyai/token)
  const home = os.homedir();
  const cfgPath = path.join(home, '.config', 'missedbyai', 'token');
  try {
    if (fs.existsSync(cfgPath)) {
      const v = fs.readFileSync(cfgPath, 'utf8').trim();
      if (v.startsWith('mba_')) return v;
    }
  } catch {
    // ignore
  }
  // 4. Fallback to ~/.zshrc so non-interactive subshells work without manual `source ~/.zshrc`
  const zshKey = readEnvFileKey(path.join(home, '.zshrc'));
  if (zshKey) return zshKey;
  return null;
}

function parseScalar(raw) {
  if (raw === 'true') return true;
  if (raw === 'false') return false;
  if (raw === 'null') return null;
  if (/^-?\d+(?:\.\d+)?$/.test(raw)) return Number(raw);
  if ((raw.startsWith('{') && raw.endsWith('}')) || (raw.startsWith('[') && raw.endsWith(']'))) {
    try {
      return JSON.parse(raw);
    } catch {
      return raw;
    }
  }
  return raw;
}

function parseArgs(tokens) {
  const obj = {};
  for (let i = 0; i < tokens.length; i++) {
    const tok = tokens[i];
    if (tok === '--json' && i + 1 < tokens.length) {
      const parsed = JSON.parse(tokens[++i]);
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        throw new Error('--json value must be a JSON object.');
      }
      Object.assign(obj, parsed);
      continue;
    }
    if (tok.startsWith('{') && tok.endsWith('}')) {
      const parsed = JSON.parse(tok);
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        throw new Error('JSON argument must be a JSON object.');
      }
      Object.assign(obj, parsed);
      continue;
    }
    const clean = tok.startsWith('--') ? tok.slice(2) : tok;
    const eq = clean.indexOf('=');
    if (eq > 0) {
      const k = clean.slice(0, eq);
      const v = clean.slice(eq + 1);
      obj[k] = parseScalar(v);
      continue;
    }
    if (tok.startsWith('--')) {
      const next = tokens[i + 1];
      if (next !== undefined && !next.startsWith('--')) {
        obj[clean] = parseScalar(next);
        i++;
      } else {
        obj[clean] = true;
      }
      continue;
    }
    throw new Error(`Unexpected argument "${tok}". Pass JSON or key=value pairs.`);
  }
  return obj;
}

function isRetryableHttpStatus(status) {
  return status >= 500 || status === 429 || status === 408;
}

function isRetryableToolErrorMessage(msg) {
  return /\bHTTP (?:408|429|5\d\d)\b/.test(msg);
}

async function rpcOnce(method, params, { timeoutMs = DEFAULT_REQUEST_TIMEOUT_MS, signal } = {}) {
  const token = resolveToken();
  if (!token) {
    throw new RpcError(
      'Error: MISSEDBYAI_TOKEN not found. Set MISSEDBYAI_TOKEN in env, project .env, ~/.config/missedbyai/token, or ~/.zshrc.',
      { retryable: false, exitCode: 2 },
    );
  }
  const url = process.env.MISSEDBYAI_URL?.trim() || DEFAULT_URL;
  const boundedTimeoutMs = Math.max(1, Math.min(Math.round(timeoutMs), MAX_TIMEOUT_SECONDS * 1000));
  const timeoutSignal = AbortSignal.timeout(boundedTimeoutMs);
  const reqSignal = signal ? AbortSignal.any([timeoutSignal, signal]) : timeoutSignal;
  let res;
  try {
    res = await fetch(url, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${token}`,
        'User-Agent': 'missedbyai-cli/1.1',
      },
      body: JSON.stringify({ jsonrpc: '2.0', id: 1, method, ...(params ? { params } : {}) }),
      signal: reqSignal,
    });
  } catch (err) {
    if (signal?.aborted) {
      throw new RpcError('Interrupted', { retryable: false, exitCode: 130 });
    }
    const isTimeout = err?.name === 'TimeoutError' || err?.name === 'AbortError' || timeoutSignal.aborted;
    const msg = isTimeout
      ? `Request timed out after ${Math.max(0.1, Math.round(boundedTimeoutMs / 100) / 10)}s`
      : `Network error: ${err?.message ?? String(err)}`;
    throw new RpcError(msg, { retryable: true, isTimeout });
  }
  const retryableHttp = isRetryableHttpStatus(res.status);
  let text;
  try {
    text = await res.text();
  } catch (err) {
    if (signal?.aborted) {
      throw new RpcError('Interrupted', { retryable: false, exitCode: 130 });
    }
    const isTimeout = err?.name === 'TimeoutError' || err?.name === 'AbortError' || timeoutSignal.aborted;
    if (!res.ok && !retryableHttp) {
      throw new RpcError(`HTTP ${res.status} (response body ${isTimeout ? 'timed out' : 'aborted'})`, {
        retryable: false,
        isTimeout,
      });
    }
    const msg = isTimeout
      ? `HTTP ${res.status} response body timed out after ${Math.max(0.1, Math.round(boundedTimeoutMs / 100) / 10)}s`
      : `Failed to read response (HTTP ${res.status}): ${err?.message ?? String(err)}`;
    throw new RpcError(msg, { retryable: true, isTimeout });
  }
  let json;
  try {
    json = JSON.parse(text);
  } catch {
    throw new RpcError(`HTTP ${res.status}: ${text.slice(0, 300)}`, {
      retryable: retryableHttp,
      reason: res.ok ? 'protocol_error' : 'fatal_error',
    });
  }
  if (!res.ok) {
    throw new RpcError(`HTTP ${res.status}: ${JSON.stringify(json)}`, { retryable: retryableHttp });
  }
  const hasResult = json && typeof json === 'object' && Object.hasOwn(json, 'result');
  const hasError = json && typeof json === 'object' && Object.hasOwn(json, 'error');
  if (!json || typeof json !== 'object' || Array.isArray(json) || json.jsonrpc !== '2.0' || json.id !== 1 || hasResult === hasError) {
    throw new RpcError(`Invalid JSON-RPC response envelope: ${text.slice(0, 300)}`, {
      retryable: false,
      reason: 'protocol_error',
    });
  }
  if (hasError) {
    throw new RpcError(`RPC Error ${json.error?.code}: ${json.error?.message}`, { retryable: false });
  }
  return json.result;
}

async function rpc(method, params, opts) {
  try {
    return await rpcOnce(method, params, opts);
  } catch (err) {
    console.error(err?.message ?? String(err));
    process.exitCode = err instanceof RpcError ? err.exitCode : 1;
    return undefined;
  }
}

async function callToolData(name, args, opts) {
  const res = await rpcOnce('tools/call', { name, arguments: args }, opts);
  if (!res || typeof res !== 'object' || Array.isArray(res)) {
    throw new RpcError('Invalid MCP tools/call result.', { retryable: false, reason: 'protocol_error' });
  }
  if (res.isError) {
    const msg = res.content?.map((c) => c.text).filter(Boolean).join('\n') || 'Tool call failed';
    throw new RpcError(msg, { retryable: isRetryableToolErrorMessage(msg) });
  }
  let out = res.structuredContent;
  if (out === undefined) {
    const txt = res.content?.[0]?.text;
    if (txt !== undefined) {
      try {
        out = JSON.parse(txt);
      } catch {
        out = txt;
      }
    } else {
      out = res;
    }
  }
  return out;
}

function writeStdout(str, signal) {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) return resolve(false);
    const onAbort = () => resolve(false);
    signal?.addEventListener('abort', onAbort, { once: true });
    process.stdout.write(str, (err) => {
      signal?.removeEventListener('abort', onAbort);
      if (err) reject(err);
      else resolve(true);
    });
  });
}

async function callTool(name, args) {
  try {
    const out = await callToolData(name, args);
    await writeStdout(typeof out === 'string' ? `${out}\n` : `${JSON.stringify(out, null, 2)}\n`);
  } catch (err) {
    console.error(err?.message ?? String(err));
    process.exitCode = err instanceof RpcError ? err.exitCode : 1;
  }
}

function positiveNum(value, name, { allowZero = false, integer = false, max = MAX_TIMEOUT_SECONDS } = {}) {
  if (value === undefined) return undefined;
  if (typeof value !== 'number' && (typeof value !== 'string' || value.trim() === '')) {
    throw new Error(`${name} must be a ${allowZero ? 'non-negative' : 'positive'} ${integer ? 'integer' : 'number'}.`);
  }
  const n = typeof value === 'number' ? value : Number(value.trim());
  if (!Number.isFinite(n) || (allowZero ? n < 0 : n <= 0) || n > max || (integer && !Number.isInteger(n))) {
    throw new Error(`${name} must be a ${allowZero ? 'non-negative' : 'positive'} ${integer ? 'integer' : 'number'} <= ${max}.`);
  }
  return n;
}

function validateWaitArgs(rawArgs) {
  for (const key of Object.keys(rawArgs)) {
    if (!VALID_WAIT_KEYS.has(key)) {
      throw new Error(`Unknown wait option "${key}". Allowed: ${[...VALID_WAIT_KEYS].join(', ')}.`);
    }
  }
  let explicitKind;
  if (rawArgs.kind !== undefined) {
    if (typeof rawArgs.kind !== 'string' || !VALID_WAIT_KINDS.has(rawArgs.kind.trim().toLowerCase())) {
      throw new Error(`kind must be one of: ${[...VALID_WAIT_KINDS].join(', ')}.`);
    }
    explicitKind = rawArgs.kind.trim().toLowerCase();
  }
  const explicitTimeout = positiveNum(rawArgs.timeout, 'timeout');
  const explicitStall = positiveNum(rawArgs.stall, 'stall', { allowZero: true });
  const explicitInterval = positiveNum(rawArgs.interval, 'interval');
  const requestTimeoutSec = positiveNum(rawArgs.requestTimeout, 'requestTimeout');
  const maxErrors = positiveNum(rawArgs.maxErrors, 'maxErrors', { integer: true, max: 100 }) ?? WAIT_MAX_CONSECUTIVE_ERRORS;
  return { explicitKind, explicitTimeout, explicitStall, explicitInterval, requestTimeoutSec, maxErrors };
}

function waitDefaults(explicitKind, scan) {
  const scanKind = String(scan?.kind ?? '').toLowerCase();
  if (explicitKind === 'peek' || (!explicitKind && scanKind === 'peek')) {
    return { timeout: 300, stall: 180, interval: 12, slowInterval: 15 };
  }
  if (explicitKind === 'draft') {
    return { timeout: 600, stall: 300, interval: 15, slowInterval: 20 };
  }
  return { timeout: 1800, stall: 600, interval: 15, slowInterval: 25 };
}

/** Progress fingerprint excluding time-interpolated `percent` so stalled stages still trip the stall guard. */
function scanFingerprint(scan) {
  return `${scan?.stage ?? ''}|${JSON.stringify(scan?.stepProgress ?? null)}|${scan?.updatedAt ?? ''}`;
}

function validateScanPayload(scan, expectedScanId) {
  if (!scan || typeof scan !== 'object' || Array.isArray(scan)) {
    throw new RpcError('Protocol error: get_scan returned a non-object payload.', { retryable: false, reason: 'protocol_error' });
  }
  if (typeof scan.id !== 'string' || scan.id !== expectedScanId) {
    throw new RpcError(`Protocol error: expected scan id "${expectedScanId}", got "${String(scan.id ?? '')}".`, {
      retryable: false,
      reason: 'protocol_error',
    });
  }
  if (typeof scan.status !== 'string' || (scan.status !== 'running' && !TERMINAL_SCAN_STATUSES.has(scan.status))) {
    throw new RpcError(`Protocol error: unexpected scan status "${String(scan.status ?? '')}".`, {
      retryable: false,
      reason: 'protocol_error',
    });
  }
  return scan;
}

function sleep(ms, signal) {
  if (ms <= 0) return Promise.resolve();
  return new Promise((resolve) => {
    if (signal?.aborted) return resolve();
    const onAbort = () => {
      clearTimeout(t);
      resolve();
    };
    const t = setTimeout(() => {
      signal?.removeEventListener('abort', onAbort);
      resolve();
    }, ms);
    signal?.addEventListener('abort', onAbort, { once: true });
  });
}

async function waitScan(scanId, rawArgs) {
  const { explicitKind, explicitTimeout, explicitStall, explicitInterval, requestTimeoutSec, maxErrors } =
    validateWaitArgs(rawArgs);
  const requestTimeoutMs = Math.round((requestTimeoutSec ?? WAIT_REQUEST_TIMEOUT_MS / 1000) * 1000);

  const ac = new AbortController();
  let interruptedSignal = null;
  const onSig = (sig) => {
    interruptedSignal = sig;
    ac.abort();
  };
  process.once('SIGINT', onSig);
  process.once('SIGTERM', onSig);

  const startedAt = performance.now();
  let lastProgressAt = startedAt;
  let lastFingerprint = null;
  let lastScan = null;
  let lastLoggedKey = null;
  let polls = 0;
  let consecutiveErrors = 0;
  let defaults = waitDefaults(explicitKind, null);
  let defaultsResolved = Boolean(explicitKind);

  const finish = async (payload, code = 0) => {
    const flushed = await writeStdout(`${JSON.stringify(payload, null, 2)}\n`, ac.signal);
    if (!flushed && interruptedSignal) {
      process.exit(interruptedSignal === 'SIGTERM' ? 143 : 130);
    }
    process.exitCode = code;
  };

  const budgets = (now) => {
    const timeoutSec = explicitTimeout ?? defaults.timeout;
    const stallSec = explicitStall ?? defaults.stall;
    const timeoutMs = timeoutSec * 1000;
    const stallMs = stallSec * 1000;
    const remainingTimeout = startedAt + timeoutMs - now;
    const remainingStall = lastScan && stallMs > 0 ? lastProgressAt + stallMs - now : Number.POSITIVE_INFINITY;
    return { timeoutSec, stallSec, timeoutMs, stallMs, remainingTimeout, remainingStall };
  };

  const checkDeadlines = async () => {
    const now = performance.now();
    const waitedSeconds = Math.round((now - startedAt) / 1000);
    const { timeoutSec, stallSec, remainingTimeout, remainingStall } = budgets(now);
    if (remainingTimeout <= 0) {
      console.error(`[mba wait] timed out after ${waitedSeconds}s (limit ${timeoutSec}s)`);
      await finish(
        {
          outcome: 'timeout',
          timedOut: true,
          reason: 'timeout',
          timeoutSeconds: timeoutSec,
          waitedSeconds,
          polls,
          scan: lastScan,
        },
        124,
      );
      return true;
    }
    if (remainingStall <= 0) {
      const stallSeconds = Math.round((now - lastProgressAt) / 1000);
      console.error(`[mba wait] stalled for ${stallSeconds}s with no progress (limit ${stallSec}s)`);
      await finish(
        {
          outcome: 'stalled',
          timedOut: true,
          reason: 'no_progress',
          stallSeconds,
          waitedSeconds,
          polls,
          scan: lastScan,
        },
        124,
      );
      return true;
    }
    return false;
  };

  try {
    while (!ac.signal.aborted) {
      if (await checkDeadlines()) return;

      const beforeReq = performance.now();
      const { remainingTimeout, remainingStall } = budgets(beforeReq);
      const effectiveReqTimeoutMs = Math.min(requestTimeoutMs, remainingTimeout, remainingStall);
      if (effectiveReqTimeoutMs <= 0) {
        if (await checkDeadlines()) return;
      }

      polls += 1;
      try {
        const rawScan = await callToolData('get_scan', { scanId }, { timeoutMs: effectiveReqTimeoutMs, signal: ac.signal });
        if (ac.signal.aborted) break;
        if (await checkDeadlines()) return;
        const scan = validateScanPayload(rawScan, scanId);
        consecutiveErrors = 0;
        lastScan = scan;
        if (!defaultsResolved) {
          defaults = waitDefaults(explicitKind, scan);
          defaultsResolved = true;
        }
        const now = performance.now();
        const waitedSeconds = Math.round((now - startedAt) / 1000);
        if (TERMINAL_SCAN_STATUSES.has(scan.status)) {
          await finish({ outcome: scan.status, timedOut: false, waitedSeconds, polls, scan }, 0);
          return;
        }
        const fp = scanFingerprint(scan);
        if (fp !== lastFingerprint) {
          lastFingerprint = fp;
          lastProgressAt = now;
        }
        const pct = scan.percent !== undefined && scan.percent !== null ? `${scan.percent}%` : '?';
        const logKey = `${fp}|${pct}`;
        if (logKey !== lastLoggedKey) {
          lastLoggedKey = logKey;
          console.error(`[mba wait] ${waitedSeconds}s status=${scan.status} stage=${scan.stage ?? '?'} ${pct}`);
        }
      } catch (err) {
        if (ac.signal.aborted) break;
        if (err instanceof RpcError && err.retryable && err.isTimeout && (await checkDeadlines())) return;
        const waitedSeconds = Math.round((performance.now() - startedAt) / 1000);
        if (!(err instanceof RpcError) || !err.retryable) {
          const reason = err instanceof RpcError ? err.reason : 'fatal_error';
          console.error(`[mba wait] fatal error: ${err?.message ?? String(err)}`);
          await finish(
            {
              outcome: 'error',
              timedOut: false,
              reason,
              error: err?.message ?? String(err),
              waitedSeconds,
              polls,
              scan: lastScan,
            },
            err instanceof RpcError ? err.exitCode : 1,
          );
          return;
        }
        consecutiveErrors += 1;
        console.error(`[mba wait] transient error (${consecutiveErrors}/${maxErrors}): ${err.message}`);
        if (consecutiveErrors >= maxErrors) {
          await finish(
            {
              outcome: 'network_error',
              timedOut: false,
              reason: 'network_error',
              error: err.message,
              waitedSeconds,
              polls,
              consecutiveErrors,
              scan: lastScan,
            },
            1,
          );
          return;
        }
      }

      if (await checkDeadlines()) return;

      const afterReq = performance.now();
      const { remainingTimeout: remT, remainingStall: remS } = budgets(afterReq);
      const baseIntervalSec =
        explicitInterval ?? (afterReq - startedAt >= 120_000 ? defaults.slowInterval : defaults.interval);
      const nextSleepMs = Math.min(baseIntervalSec * 1000, remT, remS);
      if (nextSleepMs <= 0) {
        if (await checkDeadlines()) return;
      } else {
        await sleep(nextSleepMs, ac.signal);
      }
    }
  } finally {
    process.off('SIGINT', onSig);
    process.off('SIGTERM', onSig);
  }

  if (interruptedSignal) {
    process.exitCode = interruptedSignal === 'SIGTERM' ? 143 : 130;
  }
}

function usage() {
  console.log(`Usage: mba <command> [args]

Commands:
  tools                              List all server tools (name + title)
  help <tool>                        Show full description & input schema for one tool
  instructions                       Show server workflow instructions
  call <tool> [json | k=v ...]       Call any MissedByAI MCP tool directly

Shortcuts:
  account                            get_account (balance & credit prices)
  sites                              list_sites
  goals <domain>                     list_goals (all goals, activeGoalId, counts & sharedPages)
  site <domain> [goalId=...]         get_site
  scan <scanId>                      get_scan (progress, card review & defaults)
  wait <scanId> [k=v ...]            Poll get_scan until status leaves "running" (with timeout & stall guards)
                                     Options: kind=peek|draft|audit|retest timeout=<sec> stall=<sec> interval=<sec>
                                              (pass kind=draft explicitly for draft_audit scans)
  changes <domain> [k=v ...]         list_changes (by page; pass goalId=... for multi-goal)
  questions <domain> [k=v ...]       list_questions
  question <domain> <id> [k=v ...]   get_question (full evidence & answer)
  missing <domain> [k=v ...]         list_missing_pages
  mark-fixed <domain> [k=v ...]      mark_fixed (page=/path | id=ID | ids='["a","b"]' fixed=true|false)

Examples:
  mba sites
  mba site tohd.video
  mba changes tohd.video changed=false
  mba call start_retest domain=tohd.video pending=true dryRun=true
  mba call confirm_audit '{"scanId":"20261202-xxxx","dryRun":true}'
  mba wait 20261202-xxxx kind=draft
  mba wait 20261202-xxxx kind=audit timeout=1800 stall=600
`);
}

async function main() {
  const [cmd, ...rest] = process.argv.slice(2);
  if (!cmd || cmd === '-h' || cmd === '--help') {
    usage();
    return;
  }
  if (cmd === 'instructions') {
    const init = await rpc('initialize', { protocolVersion: '2025-06-18', capabilities: {}, clientInfo: { name: 'mba-cli', version: '1.1.0' } });
    if (init) console.log(init.instructions || '');
    return;
  }
  if (cmd === 'tools') {
    const res = await rpc('tools/list');
    if (!res) return;
    for (const t of res.tools) {
      const ro = t.annotations?.readOnlyHint ? 'read' : 'write';
      console.log(`${t.name.padEnd(26)} [${ro.padEnd(5)}] ${t.title ?? ''}`);
    }
    return;
  }
  if (cmd === 'help') {
    const target = rest[0];
    if (!target) {
      usage();
      return;
    }
    const res = await rpc('tools/list');
    if (!res) return;
    const found = res.tools.find((t) => t.name === target);
    if (!found) {
      console.error(`Unknown tool: ${target}. Run "mba tools" to list available tools.`);
      process.exitCode = 1;
      return;
    }
    console.log(JSON.stringify(found, null, 2));
    return;
  }
  if (cmd === 'call') {
    const [tool, ...argTokens] = rest;
    if (!tool) {
      console.error('Usage: mba call <tool> [json | k=v ...]');
      process.exitCode = 2;
      return;
    }
    const args = parseArgs(argTokens);
    await callTool(tool, args);
    return;
  }
  // Shortcuts
  if (cmd === 'account') return callTool('get_account', {});
  if (cmd === 'sites') return callTool('list_sites', {});
  if (cmd === 'goals') {
    if (!rest[0]) throw new Error('Usage: mba goals <domain>');
    return callTool('list_goals', { domain: rest[0] });
  }
  if (cmd === 'site') {
    if (!rest[0]) throw new Error('Usage: mba site <domain>');
    return callTool('get_site', { domain: rest[0], ...parseArgs(rest.slice(1)) });
  }
  if (cmd === 'scan') {
    if (!rest[0]) throw new Error('Usage: mba scan <scanId>');
    return callTool('get_scan', { scanId: rest[0] });
  }
  if (cmd === 'wait') {
    if (!rest[0]) throw new Error('Usage: mba wait <scanId> [kind=peek|draft|audit] [timeout=<sec>] [stall=<sec>] [interval=<sec>]');
    return waitScan(rest[0], parseArgs(rest.slice(1)));
  }
  if (cmd === 'changes') {
    if (!rest[0]) throw new Error('Usage: mba changes <domain> [k=v ...]');
    return callTool('list_changes', { domain: rest[0], ...parseArgs(rest.slice(1)) });
  }
  if (cmd === 'questions') {
    if (!rest[0]) throw new Error('Usage: mba questions <domain> [k=v ...]');
    return callTool('list_questions', { domain: rest[0], ...parseArgs(rest.slice(1)) });
  }
  if (cmd === 'question') {
    if (!rest[0] || !rest[1]) throw new Error('Usage: mba question <domain> <id> [goalId=...]');
    return callTool('get_question', { domain: rest[0], id: rest[1], ...parseArgs(rest.slice(2)) });
  }
  if (cmd === 'missing') {
    if (!rest[0]) throw new Error('Usage: mba missing <domain> [k=v ...]');
    return callTool('list_missing_pages', { domain: rest[0], ...parseArgs(rest.slice(1)) });
  }
  if (cmd === 'mark-fixed') {
    if (!rest[0]) throw new Error('Usage: mba mark-fixed <domain> page=/path | id=ID');
    return callTool('mark_fixed', { domain: rest[0], ...parseArgs(rest.slice(1)) });
  }
  throw new Error(`Unknown command "${cmd}". Run "mba --help" for usage.`);
}

main().catch((err) => {
  console.error(err?.message ?? String(err));
  process.exitCode = 1;
});
