> Superseded: runtime images no longer download or include source archives.
> LICENSE/NOTICE and dependency legal texts remain. The records below describe
> prior builds and are retained for audit records, not current build steps.

# LGPL/MPL source and replacement preparation

The container carries upstream source archives and build records at
`/usr/share/doc/hypermesh-plane/sources`, with versions, URLs, sizes and
SHA-256 values in `index.json`. Sources travel inside GHCR containers, not Actions
archives. These hashes record supplied bytes; TEST continues on moving channels.

## Included materials

- certifi 2026.10.23, jwcrypto 1.6.1, orjson 3.13.0 and psycopg 3.3.8 source
  releases exactly matching `uv.lock`. The orjson archive includes its vendored
  sources and build configuration.
- psycopg-binary 3.3.8's upstream commit archive, including binary-generation
  scripts, build recipes and the PostgreSQL patch. Its CPython 3.13 Linux x86_64
  wheel, native files and SBOM are matched to the installed runtime.
- PostgreSQL 18.6, OpenSSL 3.5.8 and OpenLDAP 2.6.14 source archives named by the
  upstream recipe. Source RPMs match the wheel SBOM's cyrus-sasl, keyutils, krb5,
  e2fsprogs, libselinux and pcre versions and include distribution patches/specs.
- libxcrypt 4.5.2 source and original build scripts. The exact manylinux build
  image from the upstream wheel job records its source hash. A small original
  binary layer is included solely for static provenance comparison: its code and
  read-only-data sections match the wheel's libcrypt. It is never executed.
- Full GPL-3.0 text alongside the existing LGPL texts in the third-party notice
  bundle. Existing upstream terms and notices are unchanged.

There are 18 archives, including the recipes and comparison layer. All 15 bundled
native libraries have source mappings. This does not claim a bit-for-bit native
rebuild or a complete source audit of every base-image component. The source
mapping uses the exact upstream build, wheel SBOM and recipe, not an assumption
that another service's dependency version is equivalent.

## Extracting sources

Recipients can copy the supplied materials without starting the service:

```sh
container=$(docker create "$IMAGE")
docker cp "$container:/usr/share/doc/hypermesh-plane" ./plane-docs
docker rm "$container"
```

`$IMAGE` is the container the recipient obtained. Archives are source inputs to
inspect and modify, not programs to execute during extraction. Upstream build
scripts and source RPM specs describe their builds. The relevant upstream terms
are [MPL-2.0](https://www.mozilla.org/en-US/MPL/2.0/) and
[LGPL-3.0](https://www.gnu.org/licenses/lgpl-3.0.html); the copied component texts
remain authoritative.

## Replacing libraries

Preparation checks are confined to CI; application startup does not enforce
package signatures or refuse recipient modifications. A derived image may
install compatible replacement wheels built by its recipient:

```dockerfile
ARG IMAGE
FROM ${IMAGE}
USER root
COPY replacement-wheels/ /tmp/replacement-wheels/
RUN /usr/local/bin/python -m pip --python /app/.venv/bin/python install \
    --no-deps --force-reinstall /tmp/replacement-wheels/*.whl \
    && rm -rf /tmp/replacement-wheels
```

Keep valid original wheel filenames. Native replacements must preserve ABI and
library names, or rebuild the extension and its dependencies together using the
supplied recipes. The Apache owner license imposes no additional restriction on
debugging modifications to these dependencies; their own terms still apply.

The CI-only replacement contract bind-mounts the actual certifi and jwcrypto packages with an
added synthetic marker and the actual libpq library with an unused trailing
marker. It imports the modified Python package and loads the ABI-compatible
native library with networking disabled. No service or database starts. This
checks that recipient changes are loadable, not rebuilt-library functionality or
deployed readiness. Integration/e2e remains in scheduled nightly CI.

## Public upstream test vectors

Source archives can contain public cryptographic test vectors and example keys.
They remain scanned. A match is classified only if the archive hash, member hash,
scanner rule and line match the reviewed baseline. Changed archives/members,
runtime files and new coordinates are not exempted. These vectors are not used
as deployment credentials.
