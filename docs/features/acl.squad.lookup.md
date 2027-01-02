The caller requests only acl.squad.lookup for this route. Supply PLANE_PRIVATE_KEY or PLANE_PRIVATE_KEY_FILE with KEYCLOAK_CLIENT_KEY_ID, KEYCLOAK_ISSUER and KEYCLOAK_JWKS_URL. The shared client retries one 401 within the original deadline and keeps the request ID. No static token fallback. Requires [Identity #81](https://github.com/hyperme-sh/controlplane-identity/pull/81). See [HM-044](https://github.com/hyperme-sh/docs/blob/main/planning/roadmap.md).

Minted Squad journals use the private ACL route `/internal/plane/{scope}/snapshot`. Named journals retain the separate delegations path.
