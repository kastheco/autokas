import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { existsSync, mkdtempSync, readFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { test } from 'node:test'
import { parse } from 'yaml'
import { proxyStart } from './railway.ts'

// Run the generated startup command through config writing, without starting services.
function render(keys, succeeds = true) {
  const directory = mkdtempSync(join(tmpdir(), 'railway-proxy-'))
  try {
    const config = join(directory, 'config.yaml')
    const command = proxyStart
      .replace('mkdir -p /data/auths', `mkdir -p ${directory}/auths`)
      .replace('chmod 700 /data/auths', `chmod 700 ${directory}/auths`)
      .replace('/CLIProxyAPI/config.yaml', config)
      .replace(/pids=""[\s\S]*$/, "'")
    const result = spawnSync('/bin/bash', ['-c', command], {
      env: { PATH: process.env.PATH, ...keys },
      encoding: 'utf8',
    })
    if (!succeeds) {
      assert.notEqual(result.status, 0)
      assert.equal(existsSync(config), false)
      return
    }
    assert.equal(result.status, 0, result.stderr)
    return parse(readFileSync(config, 'utf8'))['api-keys']
  } finally {
    rmSync(directory, { recursive: true, force: true })
  }
}

for (const key of [
  'plain-key',
  'abc"def',
  'abc\\backspace\\q\\',
  'quote\'" $HOME $(exit 42) `exit 42`',
  ' leading\tline\ncarriage\rtrailing\n',
  'café 🔑\u0085\u2028\u2029',
]) {
  test(`both keys survive YAML rendering: ${JSON.stringify(key)}`, () => {
    const keys = [key, `warp:${key}`]
    assert.deepEqual(render({ CLI_PROXY_API_KEY: keys[0], WARP_PROXY_API_KEY: keys[1] }), keys)
  })
}

for (const missing of ['CLI_PROXY_API_KEY', 'WARP_PROXY_API_KEY']) {
  for (const value of [undefined, '']) {
    test(`startup rejects ${missing} when ${value === undefined ? 'missing' : 'empty'}`, () => {
      const keys = { CLI_PROXY_API_KEY: 'cli', WARP_PROXY_API_KEY: 'warp' }
      if (value === undefined) delete keys[missing]
      else keys[missing] = value
      render(keys, false)
    })
  }
}
