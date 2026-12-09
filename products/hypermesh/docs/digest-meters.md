# Gateway batch admission and drain

Before starting host work, Gateway persists a local request ID and registers it
with Plane. Plane freezes that ID, the selected meters and original Gateway
under the lease lock while the signed ticket is current and its peer allocated.
Fresh admission after signed expiry or revocation fails. This additive owner
storage is in migration 0019.

Ordinary expiry and security suspension/stop revoke access and release the peer
assignment without waiting for counts. First quantities require a current signed ticket and allocated peer even for
predeclared batches. After revocation only exact stored quantities replay.
Ordinary close drains pending work before
claiming settlement. A missing final quantity remains pending for Gateway #69;
no count is guessed and no access is restored to resolve it. Gateway #70 owns
independent count verification before third-party billing. Rollout remains off.
