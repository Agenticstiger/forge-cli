### Changed

- **A federation endpoint that holds a password is refused.** In
  `federation/upstreams.yaml`, a workspace whose `endpoint` has a `user:password@` part
  does not load. The message names the workspace and points to `auth.secret_ref`, and
  never quotes the endpoint. A user name alone, such as `ssh://git@host/...`, is allowed,
  and the other workspaces in the file load.
- **`fluid apply` says why a declared upstream workspace is missing.** When its row in
  `federation/upstreams.yaml` was refused and its `id` is valid, the finding for a pinned
  `consumes[]` entry gives the reason.
- **A `catalog` upstream can log in with a user name and password.** `auth.mode: basic`
  sends the variable that `auth.secret_ref` names as `Authorization: Basic`, as it does
  for `http_registry`.

### Upgrade notes

- Take the whole `user:password@` part out of an `https://` endpoint, the user name too:
  with one left in, the credential is not sent. An `ssh://` endpoint keeps its user name
  (`ssh://git@host/...`) and loses the password only.
- Name the environment variable that holds the credential in `auth.secret_ref`. The
  endpoint must be `https://`, and a variable other than `GITHUB_TOKEN` or `GH_TOKEN` for GitHub needs an
  entry in `FLUID_FEDERATION_SECRET_REF_ALLOWLIST`. What the variable holds depends on the
  kind:
  - `git_registry`: the token itself, with `auth.mode` `github_token`, `http_token` or
    `basic`. It is sent with the user name `x-access-token`. For a server that expects
    another user name, use an `ssh://` deploy key or a git credential helper.
  - `http_registry` and `catalog`: with `auth.mode: basic`, the base64 form of
    `user:password`. With `bearer`, a token.
- Change that password: the file is committed, so the password is in the history.
- Delete the workspace's cached clone, `~/.cache/fluid/federation-git/<workspace id>`, and
  its digest cache in the project, `.fluid/federation/<workspace id>.digest-cache.json`.
  The next `fluid apply` then fetches from the new address.
- A `catalog` workspace that has `auth.mode: basic` and an `auth.secret_ref` now sends that
  login, where it sent none. Without an `https://` endpoint and the entry in
  `FLUID_FEDERATION_SECRET_REF_ALLOWLIST`, the next fetch reports the upstream
  `unreachable` and does not check its pin; a digest already in the project's digest cache
  is used without a fetch. To fetch without a login, remove `auth.secret_ref`.
