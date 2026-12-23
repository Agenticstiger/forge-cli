### Fixed

- **`fluid apply plan.json` works on the plan it checked for the whole run.** With the OpenTofu
  engine, the saved OpenTofu plan, the environment that keys the state, the project folder and the
  files of a build are the ones that plan names, also when the file at that path is replaced,
  linked elsewhere or removed while the run goes on.
