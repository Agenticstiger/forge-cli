### Fixed

- **`fluid odps import` of a folder keeps `builds`, `packaging` and `metadata.layer`.** The
  export writes them into the ODCS contract beside each output port, and only the import of a
  single ODCS file read them back. Both now use one reader, so a folder also gives back
  `consumes`, `metadata.owner.oncall`, an expose's `title` and every other block the export
  recorded. What the product document states and somebody edited since wins over the record.
  Where the ODCS contracts of two ports disagree, the first port in the document wins. A
  warning names what is left out in either case. As before, a build comes back without
  its SQL, connection and credentials, which an export never publishes. A document written
  by somebody else can hold more, so `fluid odps import` and `fluid odcs import` now name on
  stderr the builds and the other blocks that `fluid apply` would run.
- **A Bitol ODPS v1.1.0 document comes back from an import and an export as it was.**
  `deprecated`, `context`, `synonyms` and the `id` of an input or output port were lost.
  (`vendor` on a custom property of the `description` still needs ODCS v3.2.0.) An
  export of v1.0.0, which has no field for them, now names what it leaves out.
- **One output port name in several versions can be imported and exported.** Each version is
  an expose of its own (`loans` 1.0.0 and 2.0.0 become `loans_v1_0_0` and `loans_v2_0_0`) and
  goes out again under the port's own name. Such a document was refused before. Input ports
  that share a name no longer collapse into the first. Two output ports with the same name
  and the same version are refused by name.
- **An export writes the schema and the binding filled in after an import.** Where the import
  had found no contract for a port, the export dropped them again.
