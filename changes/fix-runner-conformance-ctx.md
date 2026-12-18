### Fixed

- `RunnerConformance`, the mixin a runner author subclasses to run the conformance suite, now
  provides the `conformance_ctx` fixture its tests take. It stopped at "fixture 'conformance_ctx'
  not found" for every subclass that did not write one. The context is built from the contract
  of the module named by `fixtures`, with its input and output in a scratch folder; override
  `conformance_contract` to use another contract.
