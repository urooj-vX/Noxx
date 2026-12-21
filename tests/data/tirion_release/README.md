A synthetic "release" for testing `scripts/vm_fetch_tirion.py` offline (`--from`). **TEST ONLY, NOT TIRION.**

- The `tirion` member of each archive is a minimal ELF stub: a header plus one program header and a text marker. It is never executed.
- Archives and manifests are signed by the throwaway test key in `../openpgp`, which has no stored private key.
- `test-archive.tar.gz` is a correctly formed static AArch64 ELF archive.
- `test-archive-dynamic.tar.gz` contains a PT_INTERP stub: dynamically linked, so it must be rejected.
- `test-archive-extra.tar.gz` contains an unexpected member, so it must be rejected.
- `exe.sha256` holds the stub's SHA-256 and its size.
