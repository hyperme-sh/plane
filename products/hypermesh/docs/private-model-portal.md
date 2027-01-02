# Private model renter journey

The authenticated renter portal at `/dashboard/hypermesh/renter/models` supports
one GGUF file up to 50 GB. Incremental browser hashing and fixed 8 MiB broker
blocks avoid reading the whole file into browser memory. Interrupted uploads
resume after reselecting the exact file; session storage keeps only a manifest
request ID and block cursor. Purpose-bound upload tokens remain transient and
never receive the portal's credential headers. Configure the exact reviewed
`NEXT_PUBLIC_HYPERMESH_MODEL_UPLOAD_ORIGIN` to match the broker HTTPS origin.
This is a build-time setting: the frontend Docker builder passes its ARG into
`next build`, and the ACR workflow reads the same GitHub repository variable
(default `https://uploads.hyperme.sh`). Rebuild and promote the frontend image
when changing this origin; runtime App Service environment changes alone do not
change the browser allowlist. Unsupported filenames are rejected before hashing;
rename them to the API's ASCII filename format (at most 128 characters).

The page reports quarantine/antivirus/inspection separately from runtime
validation. Reviewed runtime profiles map compatible architecture and context;
lab success moves to human hold. Only a human-allowed exact scope enables compatible
host selection. The existing selected-host P1 offer is attached before USDC
checkout appears; normal billing and Access transfer/startup views remain in use.

Owners can revoke/delete revisions and see retention/hold state. The full backend,
AIuditor, host and infrastructure dependency stack must be deployed and verified
before enabling upload/lab/renter flags. Models above 50 GB, arbitrary scripts and
other runtime adapters remain v1+. This design does not provision live storage or runtime resources.

Validation includes rendered membership/tenant gates, human hold without checkout,
attachment before payment, incremental hash, exact broker origin and resumable
fixed blocks without persisted credentials. Live interrupted browser transfer,
malicious scan, human verdict, paid host startup and revoke/evict acceptance remain
required before customer enablement.
