### Security

- More files a command writes at a path you name are now written where they are named, as
  forge's own files are: the `--output` of `fluid market` and of a blueprint it instantiates, the
  contract `fluid odcs import` writes, the document `odcs export` writes, the `--report` of `odcs
  validate`, the documents `fluid odps export` (`--out` and `--out-dir`) and `fluid odps-bitol
  export` write, the contract `odps import` writes, the `--out` of `fluid verify`, the files
  `fluid generate dbt-tests` writes (the tests at `--out`, the `fluid_rule` and
  `fluid_unique_combination` macros, `packages.yml` and the `--coverage-out` report), and the
  contract `fluid split` rewrites. The ODCS and ODPS files `fluid generate artifacts` writes go
  through the same writer. A symbolic link at the name is replaced, unless it leads to a file in
  the same folder or below it. A folder on the way, below the folder forge runs in, that is a link
  leading outside it is refused (`output_path_leads_outside`), and a missing folder is made. An
  existing file is written in place, as before. `generate dbt-tests` checks each folder before it
  writes the tests, so a refused one leaves no tests behind without their macros. `split` refuses
  such a folder before it writes anything, in a dry run too, and writes the contract, or puts it
  back after a failed split, without following a link put at its name meanwhile.

### Upgrade notes

- A file one of these commands writes at a name that is a symbolic link is replaced by the file
  instead of being written where the link leads, unless the link leads to a file in the same
  folder or below it. A folder link below the working folder that leads outside it now stops
  `market --output`, `odcs import`, `odcs export`, `odcs validate --report`, `odps export`,
  `odps-bitol export`, `odps import`, `generate dbt-tests`, `split`, and `generate artifacts` for
  its ODCS and ODPS files (`--emit odcs`, `--emit odps-bitol`), with an error that names it
  (`verify --out` already stopped there): point the output flag at the folder you want, name the
  folder the link leads to directly as an absolute path, or make the link lead inside the project.
  For `split`, that includes a contract in a folder reached through such a link: name the contract
  by its real path, or run `split` in that folder. `split` takes `..` in its paths as written:
  `--out lnk/../dist` is `dist` in the working folder, wherever `lnk` leads. A named pipe inside
  the project is no longer taken as an output path; one outside it, or `/dev/fd/N`, still is. On
  Windows these files now end their lines with LF, as on other systems.
