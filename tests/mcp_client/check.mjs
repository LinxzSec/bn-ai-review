// The same Client.callTool output validation used by MCP clients like OpenCode.
import assert from 'node:assert/strict';
import {pathToFileURL} from 'node:url';
import path from 'node:path';

const root = process.env.BN_REVIEW_MCP_SDK_ROOT;
async function sdk(relative) {
  return import(root ? pathToFileURL(path.join(root, 'dist/esm', relative)).href : `@modelcontextprotocol/sdk/${relative}`);
}
const {Client} = await sdk('client/index.js');
const {StreamableHTTPClientTransport} = await sdk('client/streamableHttp.js');
const client = new Client({name: 'ai-review-schema-regression', version: '1'});
const transport = new StreamableHTTPClientTransport(new URL(process.argv[2]));
const checks = [];

async function error(name, args, expected) {
  const response = await client.callTool({name, arguments: args});
  assert.equal(response.isError, true);
  assert.equal(response.structuredContent, undefined);
  assert.match(response.content.map(c => c.text ?? '').join('\n'), expected);
  checks.push(`${name}: actionable error`);
}

try {
  await client.connect(transport);
  const {tools} = await client.listTools();
  for (const name of ['bn_binary_view_set_active', 'bn_binary_view_get_active', 'bn_binary_view_info']) {
    assert.ok(tools.find(t => t.name === name)?.outputSchema, `Success schema missing: ${name}`);
  }
  const idle = await client.callTool({name: 'bn_binary_view_get_active', arguments: {}});
  assert.equal(idle.structuredContent.binaryView, null);
  checks.push('bn_binary_view_get_active: valid null view');
  await error('review_function_at', {address: '0x1020'}, /Select a binary view/);
  await error('review_function_at', {function: '0x1020'}, /unknown argument/);
  await error('bn_binary_view_set_active', {binaryView: 'item_1'}, /open-item.*view_1.*view_2/s);
  await error('bn_binary_view_set_active', {binaryView: 'item_1', changed: true, mutation: 'setActive'}, /unknown argument\(s\): changed, mutation/);
  await error('bn_binary_view_info', {}, /no_active_binary_view/);
  await error('bn_variable_list', {function: '0x401128'}, /no_active_binary_view/);
  await error('bn_function_list', {}, /no_active_binary_view/);
  await error('bn_binary_view_triage', {}, /Injected native RPC error/);
  await error('bn_binary_view_set_active', {binaryView: 'view_3'}, /already-created/);
  await error('bn_open_item_save', {openItem: 'item_1'}, /blocked/);
  const selected = await client.callTool({name: 'bn_binary_view_set_active', arguments: {binaryView: 'view_1'}});
  assert.equal(selected.structuredContent.binaryView.handle, 'view_1');
  assert.equal(selected.isError, false);
  checks.push('bn_binary_view_set_active: valid view selection');
  const active = await client.callTool({name: 'bn_binary_view_get_active', arguments: {}});
  assert.equal(active.structuredContent.binaryView.handle, 'view_1');
  checks.push('bn_binary_view_get_active: selected view');
  const info = await client.callTool({name: 'bn_binary_view_info', arguments: {}});
  assert.equal(info.structuredContent.binaryView.handle, 'view_1');
  assert.equal(info.isError, false);
  checks.push('bn_binary_view_info: valid success result');
  const location = await client.callTool({name: 'review_function_at', arguments: {address: '0x1020'}});
  assert.equal(location.structuredContent.functions[0].function, '0x1000');
  assert.equal(location.structuredContent.functions[0].match, 'containing');
  checks.push('review_function_at: valid containing-function result');
  const functions = await client.callTool({name: 'bn_function_list', arguments: {}});
  assert.equal(functions.isError, false);
  checks.push('bn_function_list: valid native table');
  const range = await client.callTool({name: 'bn_function_list', arguments: {start: '0x1000', length: '0x40'}});
  assert.equal(range.isError, false);
  checks.push('bn_function_list: native union length parameter');
  console.log(JSON.stringify({client: 'MCP TypeScript SDK 1.29.0', checks, database_writes: 0}, null, 2));
} finally {
  await transport.terminateSession();
  await client.close();
}
