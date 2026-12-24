### Fixed

- **`fluid diff` and `fluid verify --state-drift` say what is in the way when a folder sits at
  `main.tf.json`** in the OpenTofu workdir. They showed an unrelated error from their own clean-up
  before. The folder is left as it is.
