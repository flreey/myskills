import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import http from 'node:http';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const MBA = path.join(__dirname, 'mba.mjs');

function startMockServer(handler) {
  return new Promise((resolve, reject) => {
    const sockets = new Set();
    const server = http.createServer(async (req, res) => {
      const chunks = [];
      for await (const chunk of req) chunks.push(chunk);
      const raw = Buffer.concat(chunks).toString('utf8');
      let body = null;
      try {
        body = JSON.parse(raw);
      } catch {
        // leave null
      }
      try {
        await handler(req, res, body);
      } catch (err) {
        if (!res.headersSent) res.statusCode = 500;
        res.end(JSON.stringify({ error: String(err) }));
      }
    });
    server.on('connection', (sock) => {
      sockets.add(sock);
      sock.on('close', () => sockets.delete(sock));
    });
    server.on('error', reject);
    server.listen(0, '127.0.0.1', () => {
      const addr = server.address();
      resolve({
        url: `http://127.0.0.1:${addr.port}/api/mcp`,
        close: () =>
          new Promise((r) => {
            for (const s of sockets) s.destroy();
            server.close(r);
          }),
      });
    });
  });
}

function runMba(args, { url, token = 'mba_test_token', watchdogMs = 5000, slowPipe = false, onSpawn } = {}) {
  return new Promise((resolve, reject) => {
    const started = performance.now();
    const child = spawn(process.execPath, [MBA, ...args], {
      env: {
        ...process.env,
        MISSEDBYAI_URL: url,
        MISSEDBYAI_TOKEN: token,
      },
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    let stdout = '';
    let stderr = '';
    let settled = false;
    let cleanupSpawn = null;
    const finishCleanup = () => {
      clearTimeout(timer);
      if (typeof cleanupSpawn === 'function') {
        const fn = cleanupSpawn;
        cleanupSpawn = null;
        fn();
      }
    };
    const timer = setTimeout(() => {
      if (settled) return;
      settled = true;
      finishCleanup();
      child.kill('SIGKILL');
      reject(new Error(`mba child exceeded watchdog (${watchdogMs}ms)\nstderr:\n${stderr}`));
    }, watchdogMs);

    if (slowPipe === 'paused') {
      child.stdout.pause();
    } else if (slowPipe) {
      child.stdout.pause();
      const drain = () => {
        const chunk = child.stdout.read(32768);
        if (chunk !== null) {
          stdout += chunk.toString('utf8');
          setTimeout(drain, 5);
        }
      };
      child.stdout.on('readable', drain);
    } else {
      child.stdout.on('data', (d) => (stdout += d.toString('utf8')));
    }
    child.stderr.on('data', (d) => (stderr += d.toString('utf8')));
    if (onSpawn) cleanupSpawn = onSpawn(child);

    child.on('error', (err) => {
      if (settled) return;
      settled = true;
      finishCleanup();
      reject(err);
    });
    child.on('close', (code, sig) => {
      if (settled) return;
      settled = true;
      finishCleanup();
      resolve({ code, signal: sig, stdout, stderr, elapsedMs: performance.now() - started });
    });
  });
}

function mcpResult(id, structuredContent) {
  return JSON.stringify({
    jsonrpc: '2.0',
    id,
    result: {
      content: [{ type: 'text', text: JSON.stringify(structuredContent) }],
      structuredContent,
      isError: false,
    },
  });
}

test('wait flushes large (~1MB) awaiting_review JSON completely over a slow stdout pipe', async () => {
  const bigPadding = 'x'.repeat(1024 * 1024);
  const srv = await startMockServer((_req, res, body) => {
    res.setHeader('Content-Type', 'application/json');
    res.end(
      mcpResult(body.id, {
        id: 'scan-big',
        kind: 'audit',
        status: 'awaiting_review',
        stage: 'card',
        percent: 100,
        review: { positioning: { summary: 'Big payload' }, padding: bigPadding, balance: { total: 500 } },
      }),
    );
  });
  try {
    const r = await runMba(['wait', 'scan-big', 'kind=draft', 'interval=0.05', 'timeout=5'], {
      url: srv.url,
      slowPipe: true,
    });
    assert.equal(r.code, 0, r.stderr);
    const out = JSON.parse(r.stdout);
    assert.equal(out.outcome, 'awaiting_review');
    assert.equal(out.scan.review.padding.length, bigPadding.length);
    assert.equal(out.scan.review.balance.total, 500);
  } finally {
    await srv.close();
  }
});

test('wait handles running -> awaiting_review, done, failed, and canceled', async () => {
  let draftPolls = 0;
  const srv = await startMockServer((_req, res, body) => {
    const id = body.params.arguments.scanId;
    res.setHeader('Content-Type', 'application/json');
    if (id === 'scan-draft') {
      draftPolls += 1;
      res.end(
        mcpResult(
          body.id,
          draftPolls < 2
            ? { id, kind: 'audit', status: 'running', stage: 'inventory', percent: 20, updatedAt: '2026-12-06T00:00:01Z' }
            : { id, kind: 'audit', status: 'awaiting_review', stage: 'card', percent: 100, review: { ok: true } },
        ),
      );
      return;
    }
    if (id === 'scan-done') {
      res.end(mcpResult(body.id, { id, status: 'done', stage: 'done', percent: 100 }));
      return;
    }
    if (id === 'scan-fail') {
      res.end(mcpResult(body.id, { id, status: 'failed', stage: 'ask', error: 'upstream_500' }));
      return;
    }
    res.end(mcpResult(body.id, { id, status: 'canceled', stage: 'ask' }));
  });
  try {
    const rDraft = await runMba(['wait', 'scan-draft', 'kind=draft', 'interval=0.05', 'timeout=5'], { url: srv.url });
    assert.equal(rDraft.code, 0, rDraft.stderr);
    assert.equal(JSON.parse(rDraft.stdout).outcome, 'awaiting_review');

    const rDone = await runMba(['wait', 'scan-done', 'interval=0.05', 'timeout=5'], { url: srv.url });
    assert.equal(rDone.code, 0, rDone.stderr);
    assert.equal(JSON.parse(rDone.stdout).outcome, 'done');

    const rFail = await runMba(['wait', 'scan-fail', 'interval=0.05', 'timeout=5'], { url: srv.url });
    assert.equal(rFail.code, 0, rFail.stderr);
    assert.equal(JSON.parse(rFail.stdout).outcome, 'failed');

    const rCancel = await runMba(['wait', 'scan-cancel', 'interval=0.05', 'timeout=5'], { url: srv.url });
    assert.equal(rCancel.code, 0, rCancel.stderr);
    assert.equal(JSON.parse(rCancel.stdout).outcome, 'canceled');
  } finally {
    await srv.close();
  }
});

test('wait trips stall guard even when display-only percent keeps rising', async () => {
  let n = 0;
  const srv = await startMockServer((_req, res, body) => {
    n += 1;
    res.setHeader('Content-Type', 'application/json');
    res.end(
      mcpResult(body.id, {
        id: 'scan-interpolated',
        status: 'running',
        stage: 'inventory',
        percent: Math.min(95, n * 10),
        stepProgress: null,
        updatedAt: '2026-12-06T00:00:00.000Z',
      }),
    );
  });
  try {
    const r = await runMba(['wait', 'scan-interpolated', 'interval=0.05', 'timeout=5', 'stall=0.25'], { url: srv.url });
    assert.equal(r.code, 124, r.stderr);
    const out = JSON.parse(r.stdout);
    assert.equal(out.outcome, 'stalled');
    assert.equal(out.timedOut, true);
    assert.equal(out.reason, 'no_progress');
  } finally {
    await srv.close();
  }
});

test('wait strictly enforces hard timeout and stall deadline even when server hangs', async () => {
  let stallPoll = 0;
  const srv = await startMockServer((_req, res, body) => {
    const id = body.params.arguments.scanId;
    if (id === 'scan-hang-total') {
      // Never reply: total timeout (0.2s) must abort well before requestTimeout (2s)
      return;
    }
    stallPoll += 1;
    if (stallPoll === 1) {
      res.setHeader('Content-Type', 'application/json');
      res.end(mcpResult(body.id, { id, status: 'running', stage: 'ask', updatedAt: '2026-12-06T00:00:00Z' }));
      return;
    }
    // Second poll hangs: stall deadline (0.2s) must abort well before requestTimeout (2s)
  });
  try {
    const rTotal = await runMba(
      ['wait', 'scan-hang-total', 'interval=0.05', 'timeout=0.2', 'requestTimeout=2', 'stall=5'],
      { url: srv.url },
    );
    assert.equal(rTotal.code, 124, rTotal.stderr);
    assert.equal(JSON.parse(rTotal.stdout).outcome, 'timeout');
    assert.ok(rTotal.elapsedMs < 1000, `expected hard timeout < 1000ms, got ${rTotal.elapsedMs}ms`);

    const rStall = await runMba(
      ['wait', 'scan-hang-stall', 'interval=0.05', 'timeout=5', 'requestTimeout=2', 'stall=0.2'],
      { url: srv.url },
    );
    assert.equal(rStall.code, 124, rStall.stderr);
    assert.equal(JSON.parse(rStall.stdout).outcome, 'stalled');
    assert.ok(rStall.elapsedMs < 1000, `expected stall abort < 1000ms, got ${rStall.elapsedMs}ms`);
  } finally {
    await srv.close();
  }
});

test('wait rejects invalid status, mismatched id, or malformed JSON-RPC envelope as protocol_error', async () => {
  const srv = await startMockServer((_req, res, body) => {
    const id = body.params.arguments.scanId;
    res.setHeader('Content-Type', 'application/json');
    if (id === 'scan-pending') {
      res.end(mcpResult(body.id, { id, status: 'pending' }));
      return;
    }
    if (id === 'scan-empty') {
      res.end(JSON.stringify({}));
      return;
    }
    if (id === 'scan-bad-rpc-id') {
      res.end(
        JSON.stringify({
          jsonrpc: '2.0',
          id: 999,
          result: { structuredContent: { id, status: 'done' }, isError: false },
        }),
      );
      return;
    }
    if (id === 'scan-both-result-error') {
      res.end(
        JSON.stringify({
          jsonrpc: '2.0',
          id: body.id,
          result: { structuredContent: { id, status: 'done' }, isError: false },
          error: null,
        }),
      );
      return;
    }
    if (id === 'scan-200-invalid-json') {
      res.end('<html>not json</html>');
      return;
    }
    res.end(mcpResult(body.id, { id: 'wrong-id', status: 'done' }));
  });
  try {
    for (const id of [
      'scan-pending',
      'scan-empty',
      'scan-bad-rpc-id',
      'scan-both-result-error',
      'scan-200-invalid-json',
      'scan-mismatch',
    ]) {
      const r = await runMba(['wait', id, 'interval=0.05', 'timeout=3'], { url: srv.url });
      assert.equal(r.code, 1, `expected exit 1 for ${id}, stderr: ${r.stderr}`);
      const out = JSON.parse(r.stdout);
      assert.equal(out.outcome, 'error');
      assert.equal(out.reason, 'protocol_error');
      assert.equal(out.polls, 1);
    }
  } finally {
    await srv.close();
  }
});

test('wait preserves HTTP 401/403 when body hangs even if outer timeout fires first, retries MCP-wrapped 502, and trips network_error after maxErrors', async () => {
  let mcp502Calls = 0;
  const srv = await startMockServer((_req, res, body) => {
    const id = body.params.arguments.scanId;
    if (id === 'scan-401-hang') {
      res.writeHead(401, { 'Content-Type': 'application/json' });
      res.flushHeaders();
      return;
    }
    if (id === 'scan-403-hang') {
      res.writeHead(403, { 'Content-Type': 'application/json' });
      res.flushHeaders();
      return;
    }
    if (id === 'scan-mcp-502') {
      mcp502Calls += 1;
      res.setHeader('Content-Type', 'application/json');
      if (mcp502Calls === 1) {
        res.end(
          JSON.stringify({
            jsonrpc: '2.0',
            id: body.id,
            result: { content: [{ type: 'text', text: 'HTTP 502 Bad Gateway' }], isError: true },
          }),
        );
        return;
      }
      res.end(mcpResult(body.id, { id, status: 'done', stage: 'done', percent: 100 }));
      return;
    }
    res.statusCode = 503;
    res.end(JSON.stringify({ error: 'unavailable' }));
  });
  try {
    const r401 = await runMba(
      ['wait', 'scan-401-hang', 'interval=0.05', 'requestTimeout=0.15', 'maxErrors=4', 'timeout=5'],
      { url: srv.url },
    );
    assert.equal(r401.code, 1, r401.stderr);
    const out401 = JSON.parse(r401.stdout);
    assert.equal(out401.outcome, 'error');
    assert.equal(out401.polls, 1);
    assert.match(out401.error, /HTTP 401/);

    const r403 = await runMba(
      ['wait', 'scan-403-hang', 'interval=0.05', 'requestTimeout=2', 'maxErrors=4', 'timeout=0.15'],
      { url: srv.url },
    );
    assert.equal(r403.code, 1, r403.stderr);
    const out403 = JSON.parse(r403.stdout);
    assert.equal(out403.outcome, 'error');
    assert.equal(out403.polls, 1);
    assert.match(out403.error, /HTTP 403/);

    const rRecover = await runMba(['wait', 'scan-mcp-502', 'interval=0.05', 'maxErrors=3', 'timeout=5'], {
      url: srv.url,
    });
    assert.equal(rRecover.code, 0, rRecover.stderr);
    assert.equal(JSON.parse(rRecover.stdout).outcome, 'done');

    const rNet = await runMba(['wait', 'scan-down', 'interval=0.05', 'maxErrors=3', 'timeout=5'], { url: srv.url });
    assert.equal(rNet.code, 1, rNet.stderr);
    const outNet = JSON.parse(rNet.stdout);
    assert.equal(outNet.outcome, 'network_error');
    assert.equal(outNet.consecutiveErrors, 3);
  } finally {
    await srv.close();
  }
});

test('wait exits promptly on SIGTERM while reading hung body or draining blocked stdout', async () => {
  let receivedBody = false;
  const bigPadding = 'y'.repeat(1024 * 1024);
  const srv = await startMockServer((_req, res, body) => {
    if (body?.params?.arguments?.scanId === 'scan-sigterm-stdout') {
      res.setHeader('Content-Type', 'application/json');
      res.end(mcpResult(body.id, { id: 'scan-sigterm-stdout', status: 'done', padding: bigPadding }));
      return;
    }
    receivedBody = true;
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.write('{"partial":');
  });
  try {
    const r = await runMba(['wait', 'scan-sigterm', 'interval=0.05', 'requestTimeout=5', 'timeout=10'], {
      url: srv.url,
      onSpawn: (child) => {
        const t = setInterval(() => {
          if (receivedBody) {
            clearInterval(t);
            child.kill('SIGTERM');
          }
        }, 20);
        return () => clearInterval(t);
      },
    });
    assert.equal(r.code, 143, `expected exit 143, got code=${r.code} sig=${r.signal} stderr=${r.stderr}`);
    assert.ok(r.elapsedMs < 1500, `expected fast SIGTERM exit, got ${r.elapsedMs}ms`);

    const rStdout = await runMba(['wait', 'scan-sigterm-stdout', 'interval=0.05', 'timeout=10'], {
      url: srv.url,
      slowPipe: 'paused',
      onSpawn: (child) => {
        const t = setTimeout(() => child.kill('SIGTERM'), 150);
        return () => clearTimeout(t);
      },
    });
    assert.equal(rStdout.code, 143, `expected exit 143 on blocked stdout, got code=${rStdout.code}`);
    assert.ok(rStdout.elapsedMs < 1500, `expected fast SIGTERM exit on blocked stdout, got ${rStdout.elapsedMs}ms`);
  } finally {
    await srv.close();
  }
});

test('wait strictly rejects typos, implicit coercions, non-integer maxErrors, and invalid kind', async () => {
  const srv = await startMockServer((_req, res) => res.end('{}'));
  try {
    for (const badArgs of [
      ['wait', 'scan-1', 'tiemout=5'],
      ['wait', 'scan-1', '--timeout', '--interval=1'],
      ['wait', 'scan-1', 'kind=bogus'],
      ['wait', 'scan-1', 'timeout=99999999'],
      ['wait', 'scan-1', 'timeout=[1]'],
      ['wait', 'scan-1', '--json', '{"stall":"   "}'],
      ['wait', 'scan-1', 'maxErrors=1.5'],
      ['wait', 'scan-1', '--json', 'null'],
    ]) {
      const r = await runMba(badArgs, { url: srv.url });
      assert.equal(r.code, 1, `expected exit 1 for ${badArgs.join(' ')}`);
      assert.ok(r.stderr.length > 0);
    }
  } finally {
    await srv.close();
  }
});
