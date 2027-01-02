### Added

- **A FLUID 0.8.0 contract has its privacy rules, placeholders, data profiles and outside
  producers again, in four more extensions of Forge.**
  `io.github.agenticstiger.forge.privacy` holds the `privacy` rules of the contract, the
  `audience` and `clearance` of a consumer, and of an output its `contributorKey`,
  `sensitiveSums`, `perturbation` and the masks `scale`, `shift` and `permute`;
  `io.github.agenticstiger.forge.placeholders` holds the `placeholders` of a column;
  `io.github.agenticstiger.forge.profiles` holds the `profile` of an output that is a data
  profile; and `io.github.agenticstiger.forge.producers` holds the `producer` of an output.
  Every command reads them as it reads those of 0.7.7.

  ```yaml
  fluidVersion: 0.8.0-preview.1
  requiredExtensions: [io.github.agenticstiger.forge.privacy]
  consumers:
    - name: city-planning
      type: dashboard
      exposeIds: [trips]
      extensions:
        io.github.agenticstiger.forge.privacy: {audience: external, clearance: internal}
  exposes:
    - exposeId: trips
      kind: table
      policy:
        privacy:
          masking: [{column: rider, strategy: hash}]
      extensions:
        io.github.agenticstiger.forge.privacy:
          masking:
            - {column: started_on, strategy: shift, params: {maxDays: 90}}
  ```

- **The schema refuses a member of `params` that `scale`, `shift` or `permute` does not have**,
  such as `salt` or `maxFactor`. The schema of 0.7.7 takes it, and there only `fluid validate` and
  a landing refuse it.

- **A finding of `fluid validate --format json` about a mask of the extension points to that
  mask**: `/exposes/0/extensions/io.github.agenticstiger.forge.privacy/masking/1`.

- **The masks of the core and those of the extension are one list.** `maskingPositions` says
  where the ones of the extension stand in it; without it they stand at the end.

- **An output that is a data profile says `kind: other`**, and `kind: data_profile` in the
  extension, so that a tool without the extension takes it for nothing else.

- **`requiredExtensions` lists each of the four, always.** A contract that leaves one out is
  refused, and `fluid validate` says which name to add. An entry of `environments` changes none
  of them; an overlay file does, as in 0.7.7.

- **An extension of Forge that `requiredExtensions` lists and that no object of the contract has
  is refused**, by every command that acts on the contract and by the library. The refusal names
  the extensions of the contract that Forge does not read: one of them is probably the one that
  was meant. Where the extension stands in an overlay alone, the contract is right with that
  `--env`, and refused without it.

- **An extension that is named like one of Forge and for what `privacy` or `profiles` holds is
  refused**, by every command that reads a contract, with the right name: a slip of the pen,
  `forge.privacy`, or `io.github.agenticstiger.forge.masking`. One of another owner or product,
  such as `org.example.privacy` or `io.github.agenticstiger.flux.masking`, is a warning that Forge does not read it, where the same object has none
  of Forge.

- **An `extensions` that is no object is refused** by every command that acts on the contract, as
  `fluid validate` refuses it.

- **An export, a catalog entry and a page say as much as of 0.7.7**: that a column is masked and
  how, that an output is a data profile, and who else writes one. They hold no setting of a mask.

- **`fluid diff --baseline` grades a change of these parts as in 0.7.7** and names the place in
  the extension. It also says when a name of an extension that protects data leaves
  `requiredExtensions`.

### Upgrade notes

- A 0.8.0 contract may now list these four names in `requiredExtensions`. Versions before this
  one refuse such a contract.
- `fluid bundle` refuses a 0.8.0 contract with an extension of Forge that cannot be read. Before,
  the command that read the bundle refused it.
