# Wallet command outcomes

Under [HM-041](https://github.com/hyperme-sh/docs/blob/main/planning/roadmap.md),
Plane provisions `user_wallet_commands` alongside wallet bindings. A command
UUID identifies one payload digest and one durable outcome. Auth may retry
both applied and rejected commands after nonce expiry. Startup preserves
those outcomes. The table contains no signatures.

This migration adds storage only. User still performs the binding and records
the outcome in one transaction pending the Plane HTTP operation.
