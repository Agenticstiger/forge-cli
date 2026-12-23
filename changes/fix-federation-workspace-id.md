### Fixed

- **A federation clone is used only from its own place in the clone cache.** That is the
  folder named after the workspace, directly inside `~/.cache/fluid/federation-git/`, and
  not a link. An `id` in `federation/upstreams.yaml` made only of dots is not valid, and its
  row does not load.
- **A workspace id that is not valid is printed on one line.** One that holds `@` or `://`
  is not shown, since it may hold a password.

### Upgrade notes

- Give a workspace whose `id` is made only of dots another id, in
  `federation/upstreams.yaml` and in `upstreamWorkspace` of each `consumes[]` entry.
- A link inside `~/.cache/fluid/federation-git/` is not used as a clone. Remove it, and the
  next fetch clones into a folder there.
- On Windows, give a workspace whose `id` ends in a dot another id: the system drops that
  dot from a folder name, so such a workspace cannot be fetched reliably.
