import cors from 'cors';
import express from 'express';
import { spawn } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { Server } from '@modelcontextprotocol/sdk/server/index.js';
import { StreamableHTTPServerTransport } from '@modelcontextprotocol/sdk/server/streamableHttp.js';
import { isInitializeRequest } from '@modelcontextprotocol/sdk/types.js';

const PORT = Number(process.env.PORT || 8000);
const STDIO_CMD = process.env.STDIO_CMD;
const MCP_PATH = process.env.STREAMABLE_HTTP_PATH || '/mcp';
const HEALTH_ENDPOINT = process.env.HEALTH_ENDPOINT || '/healthz';
const BACKEND_IDLE_TIMEOUT_MS = Number(process.env.BACKEND_IDLE_TIMEOUT_MS || 300000);
const SESSION_TIMEOUT_MS = Number(process.env.SESSION_TIMEOUT_MS || 600000);
const LOG_LEVEL = process.env.LOG_LEVEL || 'info';
const CACHE_METHODS = new Set(
  (process.env.CACHE_METHODS || 'tools/list,prompts/list,resources/list')
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean),
);
// Pass the caller's ORIGINAL Authorization header through to the stdio child, on
// tools/call only, as `params._meta.authorization`.
//
// OFF by default, and deliberately so: this bridge image is shared by every
// stdio MCP backend in the estate, and a backend that does not verify tokens has
// no business receiving them. Only cto-office-mcp (ADR-0004) sets this, because
// it verifies the Bearer against the realm JWKS itself and derives the actor
// from the verified claims.
//
// This is pass-through, never synthesis: the bridge copies the header verbatim
// and asserts nothing about it. It is attached per message rather than per child
// because one pooled child serves every session and every caller.
//
// Safe against the discovery cache by construction: CACHE_METHODS covers only
// tools/list, prompts/list and resources/list, so nothing carrying a token is
// ever cached or replayed to another caller. The guard below enforces that even
// if CACHE_METHODS is widened.
const FORWARD_AUTHORIZATION = /^(1|true|yes|on)$/i.test(
  process.env.FORWARD_AUTHORIZATION || '',
);
// Pass the caller's gateway-stamped identity headers (`x-user-sub` / `x-user-name`,
// the /social pattern — stamped by AgentGateway from verified JWT claims, OWU-10)
// through to the stdio child on tools/call only, as
// `params._meta["x-user-sub"] / params._meta["x-user-name"]`.
//
// OFF by default, same posture as FORWARD_AUTHORIZATION: this image is shared by
// every pooled stdio backend. studio-mcp (OWU-12) sets it: its shim replays the
// headers to the dashboard so the backend can apply per-owner queue isolation.
//
// Pass-through, never synthesis — but unlike authorization, the identity keys are
// also STRIPPED from client-supplied `_meta` when the flag is on: the gateway
// overwrites the HEADERS a client sends, but it cannot rewrite the JSON-RPC body,
// so a client could otherwise smuggle a spoofed `x-user-sub` past the stamping via
// `_meta`. Stripping closes that path; only the header value from the HTTP request
// (already overwritten by the gateway) reaches the child.
const FORWARD_IDENTITY = /^(1|true|yes|on)$/i.test(process.env.FORWARD_IDENTITY || '');
const IDENTITY_HEADERS = ['x-user-sub', 'x-user-name'];

function identityFromHeaders(headers) {
  const identity = {};
  for (const name of IDENTITY_HEADERS) {
    const raw = Array.isArray(headers[name]) ? headers[name][0] : headers[name];
    if (typeof raw === 'string' && raw.trim()) identity[name] = raw.trim();
  }
  return Object.keys(identity).length ? identity : null;
}

if (!STDIO_CMD) {
  throw new Error('STDIO_CMD is required');
}

const logger = {
  info: (...args) => LOG_LEVEL !== 'none' && console.log('[pool-bridge]', ...args),
  debug: (...args) => LOG_LEVEL === 'debug' && console.log('[pool-bridge:debug]', ...args),
  error: (...args) => LOG_LEVEL !== 'none' && console.error('[pool-bridge]', ...args),
};

const hasId = (msg) => Object.prototype.hasOwnProperty.call(msg, 'id');
const isResponse = (msg) => hasId(msg) && !msg.method;
const isRequest = (msg) => hasId(msg) && typeof msg.method === 'string';
const isNotification = (msg) => !hasId(msg) && typeof msg.method === 'string';
const clone = (value) => JSON.parse(JSON.stringify(value));

function cacheKey(msg) {
  return `${msg.method}:${JSON.stringify(msg.params ?? null)}`;
}

function initializedNotification() {
  return { jsonrpc: '2.0', method: 'notifications/initialized' };
}

function initializeRequest(protocolVersion) {
  return {
    jsonrpc: '2.0',
    id: `pool_init_${Date.now()}_${Math.random().toString(36).slice(2)}`,
    method: 'initialize',
    params: {
      protocolVersion,
      capabilities: {
        roots: { listChanged: true },
        sampling: {},
      },
      clientInfo: {
        name: 'mcp-stdio-pool-bridge',
        version: '0.1.7',
      },
    },
  };
}

class PooledBackend {
  constructor(stdioCmd) {
    this.stdioCmd = stdioCmd;
    this.child = null;
    this.buffer = '';
    this.pending = new Map();
    this.cache = new Map();
    this.cacheInflight = new Map();
    this.initializePromise = null;
    this.initializeResult = null;
    this.initializedSent = false;
    this.backendSeq = 0;
    this.starts = 0;
    this.lastUsedAt = 0;
    this.idleTimer = null;
  }

  stats() {
    return {
      running: Boolean(this.child),
      pid: this.child?.pid ?? null,
      starts: this.starts,
      pending: this.pending.size,
      cachedMethods: Array.from(this.cache.keys()),
      lastUsedAt: this.lastUsedAt || null,
      backendIdleTimeoutMs: BACKEND_IDLE_TIMEOUT_MS,
    };
  }

  async ensureInitialized(protocolVersion = '2025-06-18') {
    this.ensureChild();
    if (this.initializeResult) {
      return clone(this.initializeResult);
    }
    if (this.initializePromise) {
      return clone(await this.initializePromise);
    }

    const init = initializeRequest(protocolVersion);
    this.initializePromise = new Promise((resolve, reject) => {
      this.pending.set(init.id, {
        type: 'initialize',
        resolve,
        reject,
      });
      this.write(init);
    }).then((response) => {
      if (response.error) {
        throw new Error(response.error.message || 'backend initialize failed');
      }
      this.initializeResult = response.result;
      if (!this.initializedSent) {
        this.write(initializedNotification());
        this.initializedSent = true;
      }
      return clone(this.initializeResult);
    }).finally(() => {
      this.initializePromise = null;
      this.armIdleTimer();
    });

    return clone(await this.initializePromise);
  }

  ensureChild() {
    if (this.child) {
      return;
    }
    this.buffer = '';
    this.pending.clear();
    this.cache.clear();
    this.cacheInflight.clear();
    this.initializeResult = null;
    this.initializePromise = null;
    this.initializedSent = false;
    this.starts += 1;
    this.lastUsedAt = Date.now();
    logger.info(`Starting backend: ${this.stdioCmd}`);
    const child = spawn(this.stdioCmd, { shell: true, stdio: ['pipe', 'pipe', 'pipe'] });
    this.child = child;

    child.stdout.on('data', (chunk) => this.onStdout(chunk));
    child.stderr.on('data', (chunk) => {
      const text = chunk.toString('utf8').trimEnd();
      if (text) logger.error(`backend stderr: ${text}`);
    });
    child.on('exit', (code, signal) => {
      logger.error(`Backend exited: code=${code}, signal=${signal}`);
      this.child = null;
      this.initializeResult = null;
      this.initializePromise = null;
      this.initializedSent = false;
      this.cache.clear();
      for (const inflight of this.cacheInflight.values()) {
        inflight.reject(new Error('Pooled backend exited before cached discovery completed'));
      }
      this.cacheInflight.clear();
      for (const [id, pending] of this.pending.entries()) {
        if (pending.transport) {
          pending.transport.send({
            jsonrpc: '2.0',
            id: pending.originalId,
            error: { code: -32000, message: 'Pooled backend exited before responding' },
          }).catch((err) => logger.error('failed to send backend-exit error', err));
        } else if (pending.reject) {
          pending.reject(new Error('Pooled backend exited before responding'));
        }
        this.pending.delete(id);
      }
    });
    this.armIdleTimer();
  }

  write(msg) {
    this.ensureChild();
    this.lastUsedAt = Date.now();
    logger.debug('HTTP -> backend', JSON.stringify(msg));
    this.child.stdin.write(`${JSON.stringify(msg)}\n`);
    this.armIdleTimer();
  }

  onStdout(chunk) {
    this.buffer += chunk.toString('utf8');
    const lines = this.buffer.split(/\r?\n/);
    this.buffer = lines.pop() ?? '';
    for (const line of lines) {
      if (!line.trim()) continue;
      let msg;
      try {
        msg = JSON.parse(line);
      } catch {
        logger.error(`backend non-JSON: ${line}`);
        continue;
      }
      logger.debug('backend -> HTTP', JSON.stringify(msg));
      this.handleBackendMessage(msg);
    }
  }

  handleBackendMessage(msg) {
    if (isResponse(msg)) {
      const pending = this.pending.get(msg.id);
      if (!pending) {
        logger.error(`backend response for unknown id: ${String(msg.id)}`);
        return;
      }
      this.pending.delete(msg.id);
      if (pending.type === 'initialize') {
        pending.resolve(msg);
        return;
      }
      const response = clone(msg);
      response.id = pending.originalId;
      if (pending.cacheKey && response.result && !response.error) {
        this.cache.set(pending.cacheKey, clone(response.result));
      }
      if (pending.cacheEntry) {
        this.cacheInflight.delete(pending.cacheKey);
        if (response.result && !response.error) {
          pending.cacheEntry.resolve(clone(response.result));
        } else {
          pending.cacheEntry.reject(new Error(response.error?.message || 'cached request failed'));
        }
      }
      pending.transport.send(response).catch((err) => logger.error('failed to send response', err));
      this.armIdleTimer();
      return;
    }

    if (isRequest(msg)) {
      logger.error(`backend server-initiated request rejected: ${msg.method}`);
      this.write({
        jsonrpc: '2.0',
        id: msg.id,
        error: {
          code: -32000,
          message: 'Server-initiated requests are not supported by the pooled bridge',
        },
      });
      return;
    }

    if (isNotification(msg)) {
      for (const session of sessions.values()) {
        session.transport.send(msg).catch((err) => logger.error('failed to broadcast notification', err));
      }
    }
  }

  async handleClientMessage(session, msg) {
    session.lastAccessAt = Date.now();

    if (isInitializeRequest(msg)) {
      const result = await this.ensureInitialized(msg.params?.protocolVersion);
      await session.transport.send({ jsonrpc: '2.0', id: msg.id, result });
      return;
    }

    if (isNotification(msg)) {
      if (msg.method === 'notifications/initialized') {
        return;
      }
      await this.ensureInitialized();
      this.write(msg);
      return;
    }

    if (isResponse(msg)) {
      logger.debug('client response ignored', JSON.stringify(msg));
      return;
    }

    if (!isRequest(msg)) {
      logger.error('unknown client message shape', JSON.stringify(msg));
      return;
    }

    await this.ensureInitialized();
    const key = CACHE_METHODS.has(msg.method) ? cacheKey(msg) : null;
    if (key && this.cache.has(key)) {
      await session.transport.send({ jsonrpc: '2.0', id: msg.id, result: clone(this.cache.get(key)) });
      return;
    }
    if (key && this.cacheInflight.has(key)) {
      const result = await this.cacheInflight.get(key).promise;
      await session.transport.send({ jsonrpc: '2.0', id: msg.id, result: clone(result) });
      return;
    }

    const backendId = `pool_${++this.backendSeq}_${session.id}_${String(msg.id)}`;
    const forwarded = clone(msg);
    forwarded.id = backendId;
    // `key` is non-null exactly when the response would be cached and shared, so
    // requiring it to be null keeps a token off any replayable path.
    if (FORWARD_AUTHORIZATION && key === null && msg.method === 'tools/call' && session.authorization) {
      forwarded.params = forwarded.params || {};
      forwarded.params._meta = { ...(forwarded.params._meta || {}), authorization: session.authorization };
    }
    if (FORWARD_IDENTITY && key === null && msg.method === 'tools/call') {
      // Strip client-supplied identity first (anti-spoofing, see FORWARD_IDENTITY),
      // then attach this request's stamped headers — per message, never per child.
      const clientMeta = forwarded.params && forwarded.params._meta;
      if (clientMeta && typeof clientMeta === 'object' && !Array.isArray(clientMeta)) {
        for (const name of IDENTITY_HEADERS) delete clientMeta[name];
      }
      if (session.identity) {
        forwarded.params = forwarded.params || {};
        forwarded.params._meta = { ...(forwarded.params._meta || {}), ...session.identity };
      }
    }
    let cacheEntry = null;
    if (key) {
      let resolve;
      let reject;
      const promise = new Promise((res, rej) => {
        resolve = res;
        reject = rej;
      });
      promise.catch(() => {});
      cacheEntry = { promise, resolve, reject };
      this.cacheInflight.set(key, cacheEntry);
    }
    this.pending.set(backendId, {
      type: 'request',
      transport: session.transport,
      originalId: msg.id,
      method: msg.method,
      cacheKey: key,
      cacheEntry,
    });
    this.write(forwarded);
  }

  armIdleTimer() {
    if (this.idleTimer) clearTimeout(this.idleTimer);
    if (!this.child || BACKEND_IDLE_TIMEOUT_MS <= 0) return;
    this.idleTimer = setTimeout(() => {
      this.stopIfIdle();
      this.armIdleTimer();
    }, Math.max(1000, BACKEND_IDLE_TIMEOUT_MS));
  }

  stopIfIdle() {
    if (!this.child || BACKEND_IDLE_TIMEOUT_MS <= 0 || this.pending.size > 0) return;
    const idleFor = Date.now() - this.lastUsedAt;
    if (idleFor >= BACKEND_IDLE_TIMEOUT_MS) {
      logger.info(`Stopping idle backend after ${idleFor}ms`);
      this.child.kill('SIGTERM');
    }
  }
}

const backend = new PooledBackend(STDIO_CMD);
const sessions = new Map();

function sessionStats() {
  return Array.from(sessions.values()).map((session) => ({
    id: session.id,
    ageMs: Date.now() - session.createdAt,
    idleMs: Date.now() - session.lastAccessAt,
  }));
}

function createTransportSession() {
  const session = {
    id: null,
    transport: null,
    createdAt: Date.now(),
    lastAccessAt: Date.now(),
    timeout: null,
  };
  const server = new Server({ name: 'mcp-stdio-pool-bridge', version: '0.1.9' }, { capabilities: {} });
  const transport = new StreamableHTTPServerTransport({
    sessionIdGenerator: () => randomUUID(),
    onsessioninitialized: (sessionId) => {
      session.id = sessionId;
      sessions.set(sessionId, session);
      armSessionTimer(session);
      logger.info(`Session initialized: ${sessionId}`);
    },
  });
  session.transport = transport;
  server.connect(transport);
  transport.onmessage = (msg) => {
    backend.handleClientMessage(session, msg).catch((err) => {
      logger.error('client message failed', err);
      if (hasId(msg)) {
        transport.send({
          jsonrpc: '2.0',
          id: msg.id,
          error: { code: -32603, message: err.message || 'Internal pooled bridge error' },
        }).catch((sendErr) => {
          logger.error('failed to send handler error', sendErr);
          cleanupSession(session, 'handler error response failed');
        });
      } else {
        cleanupSession(session, 'notification handler failed');
      }
    });
  };
  transport.onclose = () => cleanupSession(session, 'transport closed');
  // `onerror` is NOT fatal: the SDK reports request-level refusals through it (409 on a
  // second GET SSE stream, 406 on a bad Accept, a malformed body…) while the session is
  // still valid. Tearing the session down here turned a client re-opening its GET stream
  // into a 404 on its next POST — Hermes reconnected every ~6 min and an already-executed
  // tools/call came back as "session expired", so the caller retried it (duplicate sends).
  // Sessions end on onclose, DELETE or the idle sweep.
  transport.onerror = (err) => {
    logger.error(`transport error on session ${session.id} (session kept)`, err?.message || err);
  };
  return session;
}

function cleanupSession(session, reason) {
  if (session.timeout) clearTimeout(session.timeout);
  if (session.id && sessions.get(session.id) === session) {
    sessions.delete(session.id);
    logger.info(`Session removed: ${session.id} (${reason})`);
  }
}

function armSessionTimer(session) {
  if (session.timeout) clearTimeout(session.timeout);
  if (SESSION_TIMEOUT_MS <= 0) return;
  session.timeout = setTimeout(() => {
    const idleFor = Date.now() - session.lastAccessAt;
    if (idleFor >= SESSION_TIMEOUT_MS) {
      logger.info(`Closing idle HTTP session ${session.id} after ${idleFor}ms`);
      session.transport.close();
      cleanupSession(session, 'idle timeout');
    } else {
      armSessionTimer(session);
    }
  }, Math.max(1000, SESSION_TIMEOUT_MS));
}

function maintenanceSweep() {
  const now = Date.now();
  if (SESSION_TIMEOUT_MS > 0) {
    for (const session of sessions.values()) {
      const idleFor = now - session.lastAccessAt;
      if (idleFor >= SESSION_TIMEOUT_MS) {
        logger.info(`Closing stale HTTP session ${session.id} after ${idleFor}ms`);
        session.transport.close();
        cleanupSession(session, 'maintenance idle timeout');
      }
    }
  }
  backend.stopIfIdle();
}

const app = express();
app.use(express.json({ limit: process.env.JSON_LIMIT || '10mb' }));
if (process.env.CORS_ORIGIN) {
  app.use(cors({ origin: process.env.CORS_ORIGIN, exposedHeaders: ['Mcp-Session-Id'] }));
}

app.get(HEALTH_ENDPOINT, (_req, res) => res.type('text/plain').send('ok'));
app.get('/poolz', (_req, res) => {
  res.json({
    ok: true,
    backend: backend.stats(),
    sessions: {
      count: sessions.size,
      items: sessionStats(),
    },
  });
});

app.post(MCP_PATH, async (req, res) => {
  try {
    const sessionId = req.headers['mcp-session-id'];
    let session = sessionId ? sessions.get(sessionId) : null;
    if (!session) {
      if (!sessionId && isInitializeRequest(req.body)) {
        session = createTransportSession();
      } else if (sessionId) {
        // Session ID present but unknown (harvested by the idle sweep or never ours).
        // MCP spec: a terminated/unknown session MUST get HTTP 404 so SDK clients
        // (Claude Code, Codex, ...) transparently re-initialize instead of erroring out.
        res.status(404).json({
          jsonrpc: '2.0',
          error: { code: -32001, message: 'Session not found or expired; re-initialize' },
          id: null,
        });
        return;
      } else {
        res.status(400).json({
          jsonrpc: '2.0',
          error: { code: -32000, message: 'Bad Request: No valid session ID provided' },
          id: null,
        });
        return;
      }
    }
    session.lastAccessAt = Date.now();
    armSessionTimer(session);
    // Held only for the duration of this request: transport.handleRequest drives
    // onmessage synchronously from the body we hand it, so the value a child
    // sees always belongs to the HTTP request that carried it. Cleared in
    // `finally` so a later request on the same session can never inherit it.
    if (FORWARD_AUTHORIZATION) session.authorization = req.headers.authorization || null;
    if (FORWARD_IDENTITY) session.identity = identityFromHeaders(req.headers);
    try {
      await session.transport.handleRequest(req, res, req.body);
    } finally {
      session.authorization = null;
      session.identity = null;
    }
  } catch (err) {
    logger.error('POST handling failed', err);
    if (!res.headersSent) {
      res.status(500).json({
        jsonrpc: '2.0',
        error: { code: -32603, message: 'Internal pooled bridge error' },
        id: null,
      });
    }
  }
});

async function handleSessionRequest(req, res) {
  const sessionId = req.headers['mcp-session-id'];
  const session = sessionId ? sessions.get(sessionId) : null;
  if (!session) {
    if (sessionId) {
      // Known-format but unknown/expired session -> 404 per MCP spec (clients re-initialize).
      res.status(404).send('Session not found or expired; re-initialize');
    } else {
      res.status(400).send('Invalid or missing session ID');
    }
    return;
  }
  session.lastAccessAt = Date.now();
  armSessionTimer(session);
  await session.transport.handleRequest(req, res);
}

app.get(MCP_PATH, (req, res) => {
  handleSessionRequest(req, res).catch((err) => {
    logger.error('GET handling failed', err);
    if (!res.headersSent) res.status(500).send('Internal pooled bridge error');
  });
});

app.delete(MCP_PATH, (req, res) => {
  handleSessionRequest(req, res).catch((err) => {
    logger.error('DELETE handling failed', err);
    if (!res.headersSent) res.status(500).send('Internal pooled bridge error');
  });
});

process.on('SIGTERM', () => {
  logger.info('SIGTERM received');
  backend.child?.kill('SIGTERM');
  process.exit(0);
});

process.on('SIGINT', () => {
  logger.info('SIGINT received');
  backend.child?.kill('SIGINT');
  process.exit(0);
});

setInterval(maintenanceSweep, Math.min(30000, Math.max(1000, SESSION_TIMEOUT_MS || 30000)));

app.listen(PORT, '0.0.0.0', () => {
  logger.info(`Listening on 0.0.0.0:${PORT}${MCP_PATH}`);
  logger.info(`Backend idle timeout: ${BACKEND_IDLE_TIMEOUT_MS}ms`);
  logger.info(`HTTP session timeout: ${SESSION_TIMEOUT_MS}ms`);
  logger.info(`Discovery cache methods: ${Array.from(CACHE_METHODS).join(', ') || '(none)'}`);
});
