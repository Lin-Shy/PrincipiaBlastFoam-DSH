import assert from 'node:assert/strict';
import test from 'node:test';
import { apply, failedForeground, SHELL_TOOL_NAMES } from './shell-failure-propagation.mjs';

test('supports Linux bash, sh, and legacy pwsh foreground failure detection', async () => {
  assert.deepEqual(SHELL_TOOL_NAMES, ['bash', 'sh', 'pwsh']);
  const failRes = { isError: false, content: [{ type: 'text', text: 'out' }], value: { kind: 'foreground', exitCode: 7 } };
  const okRes = { isError: false, content: [{ type: 'text', text: 'ok' }], value: { kind: 'foreground', exitCode: 0 } };

  assert.equal(failedForeground({ name: 'bash' }, failRes), true);
  assert.equal(failedForeground({ name: 'pwsh' }, failRes), true);
  assert.equal(failedForeground({ name: 'bash' }, okRes), false);
  assert.equal(failedForeground({ name: 'read' }, failRes), false);

  let handler = null;
  apply({ on(evt, fn) { if (evt === 'tools/post-execute') handler = fn; } });
  assert.ok(handler);
  const blocked = await handler({ name: 'bash' }, failRes, async () => 'passed');
  assert.equal(blocked.kind, 'block');
  assert.match(blocked.feedback[0].text, /SHELL_EXECUTION_FAILED/);
  const passed = await handler({ name: 'bash' }, okRes, async () => 'passed');
  assert.equal(passed, 'passed');
});
