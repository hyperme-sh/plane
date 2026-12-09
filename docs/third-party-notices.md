# Container dependency notices

Both container variants preserve installed dependency legal texts under
`/usr/share/doc/hypermesh-plane/third-party`. The index records distribution names,
versions, original paths and copied SHA-256 values. Missing texts, changed
supplement versions/bytes and unmatched supplements fail construction. The
neutral image audit also compares that bundle with its installed distributions.

British-spelled LICENCE files from et_xmlfile and openpyxl are preserved. The
jsonalias supplement checks installed runtime file hashes against the recorded
licensed source.

Owner legal texts retain their separate exact-byte checks. [Source and replacement preparation](../licenses/SOURCES.md) supplies matching
LGPL/MPL archives and CI import contracts. Base-image source review remains a
separate preparation step. GHCR tags select published images.
GHCR containers remain the distribution format, TEST tracks moving channels, and
integration/e2e remains in scheduled nightly CI. No Actions archives are added.
