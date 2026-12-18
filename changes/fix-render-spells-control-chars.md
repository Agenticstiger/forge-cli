### Security

- **Error text from the contract is shown with its control characters spelled.** A typed error
  (a sovereignty or residency refusal, say) quotes contract text such as an expose id or a region,
  and `fluid generate iac` runs no schema check, so an escape sequence or a bidi control in that
  text reached the terminal as written. The error panel, its plain-text form and the one-line
  detail now spell each character that is not printable (`\x1b`, `‮`), and a line break inside
  a field is kept with the lines after it indented under their label. Text with such a character
  is masked for secrets before it is spelled. The panel title is shown as text and never read as
  markup, so a title quoting `[link=...]` no longer writes a terminal hyperlink and one quoting `[/]`
  no longer stops the error from printing. Plain text prints as before, and `--json` output keeps
  every value as data.
