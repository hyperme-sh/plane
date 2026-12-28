// Run inside the pinned ACL admission checkout in manual CI only.
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {createHash} from 'node:crypto';
import {readFileSync} from 'node:fs';
import {agentDelegationBytes, agentRevocationBytes, parseAgentDelegation, signWithKeyring} from 'sociacl-ids';
import {delegationGraph} from './delegation-graph.mjs';

const fixture = name => JSON.parse(execFileSync(process.execPath, [name + '-fixture.mjs']));
const f = JSON.parse(readFileSync('fixture.json'));
const {forum, rows: statements} = fixture('owner-statement');
const {audience, delegations} = fixture('delegation');
const owner = f.genesis;
const accounts = new Map([[owner, {principal: owner, genesis: f.binding, rotations: [],
  links: new Map(), ownRevokes: [], entries: []}]]);
const context = account => ({jwks: f.jwks, policy: f.policy, pinnedIss: new Set(f.pinnedIss),
  links: account.links, revocations: account.ownRevokes, genesisEpubBindings: [account.genesis],
  now: f.now, history: () => ({ok: false, reason: 'missing-history'})});
const run = (rows, candidates, agentRequest) => delegationGraph(accounts, context, f.now,
  {forum, statements, audience, rows, candidates, ...(agentRequest ? {agentRequest} : {})});
const key = statements[0].record.nextKey;
const successor = Buffer.alloc(48);
successor[47] = 2; // public ACL fixture scalar
const sign = bytes => signWithKeyring(successor, bytes, key).value;
const {sig, ...grant} = delegations[0].record;
grant.nonce = createHash('sha256').update(JSON.stringify(['s3rch-squad-enrollment-v1', forum]))
  .digest('hex').slice(0, 32) + '1'.repeat(32);
const record = {...grant, sig: sign(agentDelegationBytes(grant))};
const delegationId = parseAgentDelegation(record).value.id;
const approved = run([], [{kind: 'delegation', record}]).snapshot.rows;
const lookup = rows => run(rows, [], {forum, delegationId, floors: {}, includeRecord: true});
const selected = lookup(approved);
assert.deepEqual(selected.record, record);
const revoke = {v: 1, principal: owner, issuedAt: f.now, delegationId};
const revoked = run(approved, [{kind: 'revocation',
  record: {...revoke, sig: sign(agentRevocationBytes(revoke))}}]).snapshot.rows;
assert.throws(() => lookup(revoked), /agent-authority-refused/);
console.log(JSON.stringify({forum, delegationId, audience, at: f.now, agent: grant.agent,
  currentKey: selected.currentKey, rows: [{kind: 'delegation', record: selected.record}], revoked}));
