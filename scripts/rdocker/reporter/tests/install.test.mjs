// Self-update in rd-reporter.mjs (--install-self): version compare, the ps parser, version markers, and the
// install itself in a temp home with a fake ps / restart / clock: atomic swap with one .bak, never a
// downgrade, the hourly throttle, the pre-swap check, and rollback when the new reporter does not stay up.
// Zero deps: `node --test reporter/tests/`.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';
import * as r from '../rd-reporter.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SRC = path.resolve(HERE, '../rd-reporter.mjs');
const UID = 501;

test('compareVersions orders by number, missing parts are 0, junk throws', () => {
  assert.equal(r.compareVersions('1.8.1', '1.8.0'), 1);
  assert.equal(r.compareVersions('1.8.0', '1.8.1'), -1);
  assert.equal(r.compareVersions('1.8', '1.8.0'), 0);
  assert.equal(r.compareVersions('1.10.0', '1.9.9'), 1);
  assert.equal(r.compareVersions('2.0.0', '10.0.0'), -1);
  assert.throws(() => r.compareVersions('1.8.x', '1.8.0'));
  assert.equal(r.parseVersion('v1.2'), null);
});

test('fileVersion reads the VERSION const of a reporter file', () => {
  assert.equal(r.fileVersion("// x\nexport const VERSION = '1.2.0'; // 1.2.0: ...\n"), '1.2.0');
  assert.equal(r.fileVersion('const V = 1'), null);
  assert.equal(r.fileVersion(fs.readFileSync(SRC, 'utf8')), r.VERSION);
});

test('parseReporterPs keeps node reporter processes only', () => {
  const ps = [
    '  100   501 omid     /opt/homebrew/bin/node /Users/omid/.local/share/rdocker/reporter/rd-reporter.mjs',
    '  101   501 omid     /opt/homebrew/bin/node /Users/omid/.local/share/rdocker/reporter/rd-reporter.mjs --scan-agent-tokens --state x',
    '  102   502 nick     /Users/nick/.nvm/versions/node/v22.1.0/bin/node /Users/nick/.local/share/rdocker/reporter/rd-reporter.mjs',
    '  103   502 nick     node /Users/nick/.local/share/rdocker/reporter/rd-reporter.mjs --config /Users/nick/.config/rdocker/reporter-ctl.json',
    '  104   503 rd       node /Users/rd/.local/state/rdocker/reporter-stage/rd-reporter.mjs --install-self --others',
    '  105   503 rd       zsh -c grep rd-reporter.mjs /Users/rd/.local/share/rdocker/reporter/rd-reporter.mjs',
    'garbage',
  ].join('\n');
  assert.deepEqual(
    r.parseReporterPs(ps).map((x) => [x.pid, x.uid, x.user]),
    [
      [100, 501, 'omid'],
      [102, 502, 'nick'],
      [103, 502, 'nick'],
    ],
  );
});

test('version markers: written only into a folder this user owns; matched to other users by pid', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'rdr-mark-'));
  const me = process.getuid();
  assert.equal(r.writeVersionMark({ dir, uid: me + 1, pid: 7 }), false); // not the owner (rd on a lent Mac)
  assert.equal(r.writeVersionMark({ dir, uid: 0, pid: 7 }), false); // never root
  assert.equal(r.writeVersionMark({ dir: path.join(dir, 'missing'), uid: me, pid: 7 }), false);
  assert.equal(r.writeVersionMark({ dir, uid: me, kind: 'ctl', pid: 42 }), true);
  assert.equal(fs.readFileSync(path.join(dir, `reporter-${me}-ctl.version`), 'utf8'), `${r.VERSION} 42\n`);
  fs.writeFileSync(path.join(dir, 'reporter-9-stats.version'), 'not a version\n');
  const marks = r.readVersionMarks(dir);
  assert.deepEqual(marks, [{ uid: me, kind: 'ctl', version: r.VERSION, pid: 42 }]);
  const rows = [
    { pid: 42, uid: me, user: 'owner' },
    { pid: 43, uid: me, user: 'owner' },
    { pid: 50, uid: 503, user: 'rd' },
  ];
  assert.deepEqual(r.otherReporters(rows, 503, marks), [
    { user: 'owner', pid: 42, kind: 'ctl', version: r.VERSION, current: true },
    { user: 'owner', pid: 43, kind: null, version: null, current: false },
  ]);
});

test('waitStarted: a crash-looping reporter fails, a steady one passes', async () => {
  let t = 0;
  const clock = { now: () => t, sleep: async (ms) => void (t += ms) };
  let n = 0;
  const loop = await r.waitStarted({ ...clock, before: [1], list: () => [1000 + Math.floor(n++ / 3)] });
  assert.equal(loop.ok, false);
  t = 0;
  const steady = await r.waitStarted({ ...clock, before: [1], list: () => (t >= 3000 ? [9] : [1]) });
  assert.deepEqual(steady, { ok: true, pid: 9 });
  t = 0;
  const none = await r.waitStarted({ ...clock, before: [1], list: () => [] });
  assert.match(none.why, /no new reporter/);
});

/** A temp home with an installed reporter of `version` and fake ops; `newUp` = does the restarted one stay up. */
function rig({ version = '1.0.0', running = true, newUp = true, check = null } = {}) {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'rdr-home-'));
  const dir = path.join(home, '.local/share/rdocker/reporter');
  fs.mkdirSync(dir, { recursive: true });
  const mjs = path.join(dir, 'rd-reporter.mjs');
  const old = version === null ? null : `export const VERSION = '${version}';\n// old body\n`;
  if (old !== null) fs.writeFileSync(mjs, old);
  let t = 1_000_000;
  let gen = 0; // bumped by each restart
  const calls = { restart: [] };
  const line = (pid) => `${pid} ${UID} rd node ${mjs}`;
  const ops = {
    ps: () => {
      if (!running) return '';
      if (gen === 0) return line(100);
      if (gen === 1) return newUp ? line(200) : ''; // the new file: up, or dead at once
      return line(300); // after the rollback restart
    },
    check: () => check,
    restart: (pids) => {
      calls.restart.push(pids);
      gen++;
      return 'fake';
    },
    now: () => t,
    sleep: async (ms) => void (t += ms),
  };
  const run = (extra = {}) => r.installSelf({ src: SRC, home, uid: UID, platform: 'test', marksDir: path.join(home, 'none'), ops, ...extra });
  const state = () => JSON.parse(fs.readFileSync(path.join(home, '.local/state/rdocker/reporter-install.json'), 'utf8'));
  return { home, dir, mjs, old, ops, calls, run, state, advance: (ms) => void (t += ms) };
}

test('installs a newer file atomically, keeps one .bak, restarts and sees it stay up', async () => {
  const g = rig();
  const res = await g.run();
  assert.equal(res.status, 'installed');
  assert.equal(res.have, '1.0.0');
  assert.equal(res.running, true);
  assert.deepEqual(g.calls.restart, [[100]]);
  assert.deepEqual(fs.readFileSync(g.mjs), fs.readFileSync(SRC));
  assert.equal(fs.readFileSync(`${g.mjs}.bak`, 'utf8'), g.old);
  assert.equal(g.state().result, 'installed');
  assert.deepEqual(fs.readdirSync(g.dir).sort(), ['rd-reporter.mjs', 'rd-reporter.mjs.bak']); // no temp or lock left
});

test('rolls back to the .bak when the new reporter does not stay up', async () => {
  const g = rig({ newUp: false });
  const res = await g.run();
  assert.equal(res.status, 'rolled-back');
  assert.match(res.why, /no new reporter/);
  assert.equal(res.running, true);
  assert.equal(g.calls.restart.length, 2);
  assert.equal(fs.readFileSync(g.mjs, 'utf8'), g.old);
  assert.equal(fs.readFileSync(`${g.mjs}.bak`, 'utf8'), g.old);
  assert.equal(g.state().result, 'rolled-back');
});

test('never downgrades, leaves a current one alone, skips a user with no reporter', async () => {
  const newer = rig({ version: '99.0.0' });
  assert.equal((await newer.run()).status, 'newer');
  assert.equal(fs.readFileSync(newer.mjs, 'utf8'), newer.old);
  const same = rig({ version: r.VERSION });
  assert.equal((await same.run({ force: true })).status, 'current');
  assert.equal(same.calls.restart.length, 0);
  const none = rig({ version: null });
  assert.equal((await none.run()).status, 'none');
  const nohome = await r.installSelf({ src: SRC, home: path.join(none.home, 'x'), uid: UID, ops: none.ops });
  assert.equal(nohome.status, 'none');
});

test('at most one attempt an hour (any client), unless forced', async () => {
  const g = rig({ newUp: false });
  assert.equal((await g.run()).status, 'rolled-back');
  g.advance(10 * 60_000);
  const again = await g.run();
  assert.equal(again.status, 'throttled');
  assert.equal(again.last, 'rolled-back');
  assert.equal(g.calls.restart.length, 2);
  g.advance(r.INSTALL_EVERY_MS);
  assert.equal((await g.run()).status, 'rolled-back');
  assert.equal((await g.run({ force: true })).status, 'rolled-back');
});

test('a new file that fails the check is never swapped in', async () => {
  const g = rig({ check: 'node --check failed: boom' });
  const res = await g.run();
  assert.equal(res.status, 'refused');
  assert.equal(fs.readFileSync(g.mjs, 'utf8'), g.old);
  assert.equal(fs.existsSync(`${g.mjs}.bak`), false);
  assert.equal(g.calls.restart.length, 0);
});

test('installs without a restart when no reporter is running; another install in progress = busy', async () => {
  const g = rig({ running: false });
  const res = await g.run();
  assert.equal(res.status, 'installed');
  assert.equal(res.running, false);
  assert.equal(g.calls.restart.length, 0);
  const b = rig();
  fs.mkdirSync(path.join(b.dir, '.install.lock'));
  assert.equal((await b.run()).status, 'busy');
  assert.equal(fs.readFileSync(b.mjs, 'utf8'), b.old);
});

test('--others lists other users\' reporters with their marker version', async () => {
  const g = rig({ version: r.VERSION });
  const marks = fs.mkdtempSync(path.join(os.tmpdir(), 'rdr-marks-'));
  fs.writeFileSync(path.join(marks, 'reporter-502-stats.version'), '1.8.1 77\n');
  fs.writeFileSync(path.join(marks, 'reporter-505-ctl.version'), '1.8.0 79\n');
  const ps = g.ops.ps;
  g.ops.ps = () => `${ps()}\n77 502 nick node /Users/nick/.local/share/rdocker/reporter/rd-reporter.mjs\n78 504 ethan node /Users/ethan/.local/share/rdocker/reporter/rd-reporter.mjs\n79 505 eve node /Users/eve/.local/share/rdocker/reporter/rd-reporter.mjs`;
  const res = await g.run({ others: true, marksDir: marks });
  assert.equal(res.status, 'current');
  assert.deepEqual(res.others, [
    { user: 'nick', pid: 77, kind: 'stats', version: '1.8.1', current: r.compareVersions('1.8.1', r.VERSION) >= 0 },
    { user: 'ethan', pid: 78, kind: null, version: null, current: false },
    { user: 'eve', pid: 79, kind: 'ctl', version: '1.8.0', current: false },
  ]);
});
