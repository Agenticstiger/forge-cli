### Changed

- **`fluid generate transformation` says which declared BigQuery table no dbt model builds**, and
  `fluid validate` gives the same as a note. A generated model has the name of the expose or
  the build. Where `binding.location.table` is another name, dbt fills a second table and the
  declared one stays as it is. The line names the declared table and, where the model of the
  expose or the build fills another one, that table too. The generated project does not
  change. `fluid validate` reads the contract only, so it does not know a model that you added
  to the project yourself. For a build with a `repository` whose SQL does not stand in the contract
  it says nothing: run `fluid generate transformation` to see it.
