### Security

- More files a command writes at a path you name are now written where they are named, as forge's
  own files are: the `--out` folder and `MANIFEST.json` of `fluid generate artifacts` (with its
  policy bindings and Spark job files), the contract `fluid forge data-model` writes with its
  `.model.json`, `.model.md` and OSI sidecars, its `--emit-ddl-dir` and
  `--emit-dimensional-variants` files and the file `forge data-model dump-ddl` writes, the contract
  `fluid forge`, `fluid forge ai` and `fluid init` write or put back, the contract `fluid contract
  apply-suggestion` writes and its `.bak` backup, and the ODPS v4.1 provider's file. A symbolic
  link at a new file's name is replaced, unless it leads to a file in the same folder or below it
  (a DDL or variant file's name that leads out of its folder is refused, as before). A folder on
  the way, below the folder forge runs in, that is a link leading outside it is refused
  (`output_path_leads_outside`) before anything is made, cleared or written: `generate artifacts`
  no longer makes its `--out` folder, or clears an earlier run's output from it, through such a
  link, `forge data-model` no longer starts its session in that folder, and `mask` no longer makes
  its `--out` folder there. A contract a command edits in place (`forge ai --refine`, `contract
  apply-suggestion` without `--out`, `contract migrate-product-type --write`) is still reached
  through links that stay inside the project; a link that takes it outside is refused.

### Upgrade notes

- A file one of these commands writes at a name that is a symbolic link is replaced by the file
  instead of being written where the link leads, unless the link leads to a file in the same folder
  or below it. A folder link below the working folder that leads outside it, or a link that takes a
  contract edited in place outside it, now stops `generate artifacts`, `forge`, `init`, `forge
  data-model`, `forge ai`, `mask` and `contract apply-suggestion` / `migrate-product-type` with an
  error that names it: point the flag at the folder you want, name the folder or file the link
  leads to directly as an absolute path, or make the link lead inside the project. A named pipe
  inside the project is no longer taken as an output path; one outside it, or `/dev/fd/N`, still
  is. On Windows these files now end their lines with LF, as on other systems.
