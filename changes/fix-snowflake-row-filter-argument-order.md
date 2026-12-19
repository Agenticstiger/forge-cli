### Security

- **A Snowflake row filter over two or more columns tests each condition against the right
  column.** A row filter over two or more columns could test a condition against the other
  column: the provider lists the filter's columns in its own order, and the module numbered the
  policy's arguments in another. The filter could then show rows it should hide, and hide rows
  it should show, when the two columns shared a type, and the apply failed when they did not.
  The module now numbers the arguments in the provider's order.

### Upgrade notes

- A filter whose columns were bound the wrong way round has its policy replaced once at the
  next apply: the new policy is created before the old one is dropped. From then on the filter
  reads the right columns, so the rows it shows can change. Check such a filter after the
  upgrade. Masking policies are not affected.
- A row filter over two or more columns is refused, before `tofu init`, when `tofu` is built for
  a 32-bit platform (`386`, `arm` or `mips`): the provider lists the columns in an order that
  holds for 64-bit builds only. Run a 64-bit OpenTofu. When the platform of `tofu` cannot be
  read, the machine forge runs on decides: a known 64-bit machine is let through, any other is
  refused. A module applied by hand, without forge, is not checked.
