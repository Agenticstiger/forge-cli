### Fixed

- **`fluid validate` fails when its governance check cannot run.** The check that refuses
  grants, masks and row filters a target cannot apply swallowed its own crash and logged it only
  with `--verbose`, so the contract was reported valid with none of that checked. It is an error
  now (`ERR_CONTRACT_CHECK_FAILED`, a check that did not run), naming the exception's class; its
  message is not shown, since it could quote the contract. A contract with schema errors gets
  no such error: it is not valid already, and its schema errors are the fix.
- `fluid policy compile` reports a grant it refuses under its own event,
  `policy_compile_refused`, with the fix, not as `policy_compiler_crashed` with advice to read a
  traceback.
- `fluid policy-apply` on a Snowflake contract says what `fluid apply` writes there (grants,
  masking policies and a row access policy) instead of the generic cloud text.
