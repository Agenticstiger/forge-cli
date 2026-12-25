### Fixed

- **A contract imported from an ODPS bundle exports ODCS files that import alone.** Such a file
  recorded what the ODPS import had kept for itself, and a port version that is no semantic
  version, so `fluid odcs import` of the one file gave a contract that `fluid validate` refused.
  The first is not recorded now, and the second is kept in `extensions.odcs`, from where an export
  writes it again. A file that an earlier version wrote imports too.
- **An input port that an ODPS export made of a build's source goes with the build.** After an
  import it stayed in every later export, also when the build or the stream was deleted. The
  export leaves it out now and says so. A source that names no streams no longer gets a second
  port after an import.
- **Tags come back where the contract had them.** Equal tags at the root and in `metadata` came
  back from an ODPS bundle in `metadata` only, and tags in `metadata` came back from an ODCS file
  at the root too. In a file that an earlier version wrote, equal tags in both places cannot be
  told from tags in `metadata`, and are read as those.
