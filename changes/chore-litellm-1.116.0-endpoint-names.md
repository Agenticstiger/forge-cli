### Changed

- **The list of endpoint names litellm reads covers litellm 1.116.0.** Its provider code reads
  three new ones, each an address that a provider's key is sent to:
  `ANTHROPIC_GOOGLE_CLOUD_BASE_URL`, `ANTHROPIC_GOOGLE_CLOUD_API_BASE` and `BIVIA_API_BASE`. A
  project dotenv file may set one only together with `FLUID_LLM_API_KEY`, as for every other
  name on the list.
