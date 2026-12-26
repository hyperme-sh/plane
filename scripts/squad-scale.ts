import { readFileSync } from "node:fs";
import { createSeaPair } from "./lib/identity/sea";
import { historyProof, prove } from "./lib/identity/browser-enrollment";
import { prepareSquad, verifiedOwner } from "./lib/squad-owner-journal";
import { ownerRotateId } from "sociacl-ids/owner-chain";

async function main() {
  const input = JSON.parse(readFileSync(0, "utf8"));
  if (input.result) {
    console.log(verifiedOwner(input.squad, input.at, input.result, input.at));
    return;
  }
  process.env.NEXT_PUBLIC_MEDIA_TENANT_ID = input.tenant;
  Date.now = () => input.at * 1000;
  const proofs = [];
  let squad;
  for (const start of input.starts) {
    const pair = await createSeaPair();
    const { iss, sub } = start.history;
    proofs.push({ ...await prove(start, pair), ...await historyProof(start, pair, iss, sub) });
    if (proofs.length === 65) squad = await prepareSquad(pair);
  }
  if (!squad) throw Error("missing owner 65");
  const { rotation, ownership, forum } = squad;
  console.log(JSON.stringify({ proofs, squad, rows: [
    { kind: "owner-rotate", soul: ownerRotateId(rotation), record: rotation },
    { kind: "object", soul: forum, record: ownership },
  ] }));
}
void main();
