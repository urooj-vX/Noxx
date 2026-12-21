Test vectors for `scripts/openpgp_verify.py`, generated with GnuPG in a throwaway keyring that was then discarded.
**TEST ONLY.** The keys belong to nobody, no private key is stored anywhere, and they must never be trusted for anything.

- `key.gpg` / `key.asc`: RSA-3072 certify-only primary key, with an RSA-3072 signing subkey and an encryption subkey. The fingerprint is in `fingerprint.txt`.
- `data.txt.sig` (SHA-256, binary) and `data.txt.asc` (SHA-512, armored): signatures by the signing subkey over `data.txt`.
- `data.txt.textmode.sig`: a text-mode signature (type 0x01). The verifier must reject it.
- `key-revoked.gpg`: the same key plus its revocation signature. It must be rejected.
- `short.gpg` / `short.sig`: an RSA-2048 key and its signature. They fail the 3072-bit minimum.
