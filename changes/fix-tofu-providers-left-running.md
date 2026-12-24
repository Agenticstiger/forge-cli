### Fixed

- **A command whose OpenTofu run is cut short leaves no provider process behind.** On a timeout, on
  Ctrl-C, and on SIGTERM or SIGHUP (a stopped container or pod, a closed terminal), forge now
  interrupts OpenTofu, waits up to 30 seconds for it to give its state lock back, and then ends what
  is left of it and of the providers it started. Before, a provider could keep running, and SIGTERM
  ended forge without waiting. Only a second Ctrl-C does not wait.

### Upgrade notes

- After Ctrl-C or SIGTERM a command that runs OpenTofu can take up to 30 seconds to end. Give a
  container or a pod at least that long between SIGTERM and SIGKILL.
- OpenTofu now runs in a session of its own, without the terminal. A credential helper that asks its
  question on `/dev/tty` while OpenTofu runs can no longer do so: sign in before the command. Ctrl-Z
  stops forge and not OpenTofu.

### Known issues

- forge can only pass on a signal that reaches it. A CI runner may signal the shell of the step and not
  the command in it, as GitHub's does when a job is cancelled. SIGTERM to `fluid ship` alone ends
  `fluid ship`, and the stage it had started runs on to its end, as before.
- On Windows, and for a program that calls `fluid_build.engine`, OpenTofu is stopped as before: a
  provider can stay when OpenTofu has to be killed, and SIGTERM does not wait. The same holds when a
  command itself is killed or gets SIGQUIT.
