### Known issues

- `fluid validate` can take minutes for a contract with `consumes` and a product type or layer that
  lies in no project. It then reads every `*.fluid.yaml` under the contract's folder and up to three
  folders above it; from a folder in your home directory that can be the whole disk. A `.git` or an
  empty `.fluid` folder beside the contract stops that.
