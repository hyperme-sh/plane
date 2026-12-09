# Current billing authority

`USER_SCOPED_AUTHORITY_REQUIRED=1` makes lease creation and checkout-principal
resolve current billing authority through User over verified HTTPS. Configure
`USER_AUTHORITY_URL` and, for the private CA, `USER_AUTHORITY_CA_FILE`.
The same signed caller bearer is forwarded; no asserted subject or service key
substitutes for it. The owner reply must bind nonce, tenant, subject and freshness.
Unavailable, malformed, revoked or ambiguous authority fails closed.

The renter ID is the User-owned identity ID from that current context. An explicit
body renter must match it. Cached renter groups cannot preserve a revoked billing
grant or block a newly authorized one. Payment repeats the current check before
creating its obligation. The existing settlement path is unchanged.

This requires User's billing-context contract and the coordinated canonical TEST
activation. Publishing or merging this code does not establish live acceptance.

Existing lease lifecycle checks use User's independent identity-context rather
than billing membership. The canonical User ID can differ from the provider's
subject; completion, unpaid withdrawal and usage ownership compare the current
canonical identity against Plane's durable renter ID. Renewals additionally need
current billing authority before any lease mutation. Operator paid-close checks
revalidate current User approval authority; stale operator claims cannot settle.

Token-attempt quantity contracts accept optional `model_revision` on reservations
and final usage. When reserved, it must match exactly on finalization; a missing
or different revision is rejected. Legacy callers omit the field and retain their
original payload shape. Neither absence nor a catalog model name proves an exact
artifact revision. Clients enable this extension only with compatible peers.

Final usage may include `cached_input_tokens` and `reasoning_tokens`. Unknown
values are omitted, not zero. Cache must not exceed input and reasoning must not
exceed output; these subcounts never add to the totals. An overage remains the
actual measured quantity even when it exceeds the reservation. Duplicate final
submissions must match exactly, including optional metadata. Monetary settlement
remains separate from this quantity contract.
