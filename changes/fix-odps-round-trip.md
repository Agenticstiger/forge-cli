### Fixed

- **`fluid odps import` of a folder keeps `builds`, `packaging` and `metadata.layer`.** The
  export writes them into the ODCS contract beside each output port, and only the import of a
  single ODCS file read them back. Both now use one reader, so a folder also gives back
  `consumes`, `metadata.owner.oncall`, an expose's `title` and every other block the export
  recorded. Where the ODCS contracts of two ports disagree, the first port in the document
  wins and a warning names the block and both ports. As before, a build comes back without
  its SQL, connection and credentials, which an export never publishes.
