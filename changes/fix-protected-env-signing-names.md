### Fixed

- **A project `.env` no longer sets the names that decide what a cosign signature check is made
  against.**
  - Cosign reads a `COSIGN_<FLAG>` variable for every command-line flag it is not given, so every
    `COSIGN_*` name is protected, like `AWS_CONFIG_FILE`: `COSIGN_TRUSTED_ROOT`, `COSIGN_KEY`,
    `COSIGN_CERTIFICATE_CHAIN`, `COSIGN_INSECURE_IGNORE_TLOG`, `COSIGN_REPOSITORY`,
    `COSIGN_PKCS11_MODULE_PATH` and the rest. The two credentials stay loadable:
    `COSIGN_PASSWORD` and `COSIGN_PKCS11_PIN`.
  - The Sigstore root, log key and timestamp authority files (`SIGSTORE_ROOT_FILE`,
    `SIGSTORE_REKOR_PUBLIC_KEY`, `SIGSTORE_CT_LOG_PUBLIC_KEY_FILE`,
    `SIGSTORE_TSA_CERTIFICATE_FILE`), the TUF settings (`TUF_ROOT`, `TUF_MIRROR`,
    `TUF_ROOT_JSON`, `SIGSTORE_NO_CACHE`) and the three names the Vault and AWS key clients read
    for a `hashivault://` or `awskms://` verify key (`TRANSIT_SECRET_ENGINE_PATH`,
    `VAULT_KEY_PREFIX`, `AWS_TLS_INSECURE_SKIP_VERIFY`) are protected by name. `SIGSTORE_ID_TOKEN`
    stays loadable.
  - A classification test lists the names cosign v2.6.1 and v3.1.7 read, the two the TUF client
    reads, the names a newer cosign checks and the variable form of its flags.

### Upgrade notes

- A project `.env` that sets any of these names has them ignored, with the usual notice that names
  them: every `COSIGN_` name except `COSIGN_PASSWORD` and `COSIGN_PKCS11_PIN`, `SIGSTORE_ROOT_FILE`,
  `SIGSTORE_REKOR_PUBLIC_KEY`, `SIGSTORE_CT_LOG_PUBLIC_KEY_FILE`, `SIGSTORE_TSA_CERTIFICATE_FILE`,
  `SIGSTORE_NO_CACHE`, `TUF_ROOT`, `TUF_MIRROR`, `TUF_ROOT_JSON`, `TRANSIT_SECRET_ENGINE_PATH`,
  `VAULT_KEY_PREFIX` and `AWS_TLS_INSECURE_SKIP_VERIFY`. Set them in the shell, in CI, or in the
  file `FLUID_SECRETS_FILE` names.
