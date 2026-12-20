### Fixed

- **Names from the contract are spelled out where a terminal would not show them as written.**
  Before a build-mode apply, the warning that a Snowflake build's role reads masked values,
  its note that a build was not checked, and the note `fluid plan` prints name builds,
  exposes, columns and roles from the contract and the role the server reports. Each name is
  now shown as typed errors show contract text: a right-to-left override (U+202E), which
  showed the rest of the line reversed, and every other character a terminal would not show as
  written is spelled out (`\u202e`), and a line break is kept with the next line set deeper
  than the warning's own lines and the plan's items, so a name cannot pose as another line. A
  lone surrogate, which a JSON contract can hold and which cannot be written at all, made the
  warning raise and the apply fail; it is spelled too. The `--log-file` event keeps each name
  as written: its JSON escapes such characters.
  The `orchestration.tasks[<name>]` that `fluid validate` and the Snowflake emitter put in
  front of a task's messages spells such characters in the name the same way, and a line break
  as `\n`, so the label stays on the line of its message.
