import assert from 'node:assert/strict';
import { mkdtempSync, mkdirSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';

import {
  ROUTE_PREFIX,
  admitLocalOwner,
  createBootstrapRuntime,
  name,
  renderTriBridgeBinding,
} from './host.mjs';

function makeConnection(kind = 'owner') {
  return {
    admit() {
      return { peer: { principal: { kind } } };
    },
  };
}

test('admitLocalOwner allows loopback owner and rejects forwarded or non-owner requests', () => {
  const okReq = new Request(`http://127.0.0.1:19387${ROUTE_PREFIX}/health`, {
    headers: { host: '127.0.0.1:19387' },
  });
  assert.equal(admitLocalOwner(makeConnection('owner'), okReq).ok, true);

  const nonOwner = admitLocalOwner(makeConnection('guest'), okReq);
  assert.equal(nonOwner.ok, false);
  assert.equal(nonOwner.status, 403);

  const proxiedReq = new Request(`http://127.0.0.1:19387${ROUTE_PREFIX}/health`, {
    headers: { host: '127.0.0.1:19387', 'x-forwarded-for': '10.0.0.2' },
  });
  const proxied = admitLocalOwner(makeConnection('owner'), proxiedReq);
  assert.equal(proxied.ok, false);
  assert.equal(proxied.status, 403);

  const remoteReq = new Request(`https://example.com${ROUTE_PREFIX}/health`, {
    headers: { host: 'example.com' },
  });
  const remote = admitLocalOwner(makeConnection('owner'), remoteReq);
  assert.equal(remote.ok, false);
  assert.equal(remote.status, 403);
});

test('renderTriBridgeBinding emits sanitized neutral binding without role bias', () => {
  assert.equal(name, 'tri-bridge-bootstrap');
  const rendered = renderTriBridgeBinding({
    group: {
      group_id: 'demo-proj',
      project_path: '/tmp/demo-proj',
      codex_thread_id: 'codex-t1',
      agy_conversation_id: 'agy-c1',
    },
    rootSessionId: 'dsh-s1',
    isSubagent: false,
    bridgeScript: '/opt/skills/agy-codex-bridge/scripts/bridge.py',
  });
  assert.ok(rendered);
  assert.match(rendered, /<agy_codex_bridge_binding>/);
  assert.match(rendered, /schema: agy-codex-bridge\.binding\.v1/);
  assert.match(rendered, /group_id: demo-proj/);
  assert.match(rendered, /--from dsh --to codex/);
  assert.match(rendered, /--from dsh --to agy/);
  assert.match(rendered, /怎么分工完全由用户决定/);
});

test('createBootstrapRuntime serves /health, /status, and /relay with steer and followup', async () => {
  const root = mkdtempSync(join(tmpdir(), 'tbb-test-'));
  try {
    const bridgeHome = join(root, 'bridge-home');
    mkdirSync(bridgeHome, { recursive: true });
    const fakeScript = join(root, 'bridge.py');
    writeFileSync(fakeScript, '#!/usr/bin/env python3\n', 'utf8');

    const groupRecord = {
      group_id: 'demo-proj',
      project_path: root,
      status: 'active',
      dsh: { session_id: 'dsh-s1', workspace_id: 'ws-1' },
      codex: { thread_id: 'codex-t1' },
      agy: { conversation_id: 'agy-c1' },
    };
    writeFileSync(
      join(bridgeHome, 'groups.json'),
      JSON.stringify({ schema_version: 2, groups: { 'demo-proj': groupRecord } }),
      'utf8',
    );

    const calls = [];
    const fakeAgent = {
      status: 'running',
      session: { header: { cwd: root } },
      steer(msg) {
        calls.push({ kind: 'steer', msg });
      },
      followup(msg) {
        calls.push({ kind: 'followup', msg });
      },
    };
    const agents = new Map([['dsh-s1', fakeAgent]]);
    const runtime = createBootstrapRuntime({
      connection: makeConnection('owner'),
      workspaceRegistry: {},
      agents,
      sessionController: { async resolveAgent() { return null; } },
      homeDir: bridgeHome,
      bridgeScript: fakeScript,
    });

    const routeMap = new Map(runtime.routes.map((r) => [r.path, r.fetch]));

    const healthResp = await routeMap.get(`${ROUTE_PREFIX}/health`)(
      new Request(`http://127.0.0.1:19387${ROUTE_PREFIX}/health`, { headers: { host: '127.0.0.1:19387' } }),
    );
    assert.equal(healthResp.status, 200);
    const healthJson = await healthResp.json();
    assert.equal(healthJson.ok, true);
    assert.equal(healthJson.plugin, 'tri-bridge-bootstrap');
    assert.equal(healthJson.relayAvailable, true);

    const statusResp = await routeMap.get(`${ROUTE_PREFIX}/status`)(
      new Request(`http://127.0.0.1:19387${ROUTE_PREFIX}/status?sessionId=dsh-s1`, {
        headers: { host: '127.0.0.1:19387' },
      }),
    );
    assert.equal(statusResp.status, 200);
    const statusJson = await statusResp.json();
    assert.equal(statusJson.ok, true);
    assert.equal(statusJson.bound, true);
    assert.equal(statusJson.group.group_id, 'demo-proj');

    // steer when running & mode=auto
    const steerResp = await routeMap.get(`${ROUTE_PREFIX}/relay`)(
      new Request(`http://127.0.0.1:19387${ROUTE_PREFIX}/relay`, {
        method: 'POST',
        headers: { host: '127.0.0.1:19387', 'content-type': 'application/json' },
        body: JSON.stringify({
          groupId: 'demo-proj',
          sessionId: 'dsh-s1',
          expectedCwd: root,
          fromPeer: 'codex',
          messageId: 'msg-steer-1',
          mode: 'auto',
          text: 'Codex check complete',
        }),
      }),
    );
    assert.equal(steerResp.status, 200);
    const steerJson = await steerResp.json();
    assert.equal(steerJson.deliveryMode, 'steer');

    // followup when explicit mode=followup
    fakeAgent.status = 'idle';
    const followResp = await routeMap.get(`${ROUTE_PREFIX}/relay`)(
      new Request(`http://127.0.0.1:19387${ROUTE_PREFIX}/relay`, {
        method: 'POST',
        headers: { host: '127.0.0.1:19387', 'content-type': 'application/json' },
        body: JSON.stringify({
          groupId: 'demo-proj',
          sessionId: 'dsh-s1',
          expectedCwd: root,
          fromPeer: 'agy',
          messageId: 'msg-follow-2',
          mode: 'followup',
          text: 'AGY follow-up note',
        }),
      }),
    );
    assert.equal(followResp.status, 200);
    const followJson = await followResp.json();
    assert.equal(followJson.deliveryMode, 'followup');

    assert.equal(calls.length, 2);
    assert.equal(calls[0].kind, 'steer');
    assert.equal(calls[1].kind, 'followup');
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});
