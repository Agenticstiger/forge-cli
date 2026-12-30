### Added

- **The authoring skill looks for four facts.** A coding agent that uses
  `authoring-fluid-contracts` writes what one row is, what a special value means, which unit
  or currency a number is in, and what must not be added up into the descriptions, as far as
  the request and the data say so. It asks for the rest in its report instead of guessing.
- **`fluid forge` shows the questions that stay open.** A headless agent's final message is
  printed after the contract passes (its last 4,000 characters, secrets masked), and a
  one-call run lists up to 8 of the `# Open:` comment lines at the top of the contract it
  wrote. The prompts name the same four facts, and a headless agent is told to assume nothing
  about them.
