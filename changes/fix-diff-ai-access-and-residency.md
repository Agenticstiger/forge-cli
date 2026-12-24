### Fixed

- **`fluid diff --baseline` reads `exposes[].policy.agentPolicy`.** It looked for a root
  `agentPolicy`, which no contract can have, so AI access could be taken away unseen. It now
  compares whom the MCP gateway lets in before and after, by model and by use case, and the
  token limits it refuses calls by. `agent_policy_narrowed` (breaking) names what was taken away,
  `agent_policy_widened` (non-breaking) what was given. `canReason` and `canStore` count too. A
  change of any other key, such as `retentionPolicy`, is listed as `agent_policy_changed` (info).
- **It compares what `sovereignty` enforces before and after.** A first `allowedRegions`, a new
  `deniedRegions` or a `jurisdiction` was not reported, nor was a rule taken back. Breaking are
  `sovereignty_regions_narrowed` (the data may have to move), `sovereignty_residency_loosened` (it
  may leave the place it was promised to stay in) and `sovereignty_callers_narrowed` (the MCP
  gateway serves only callers proven to be in the jurisdiction). Compared is what the check of
  `fluid validate` refuses, and the gateway. A change that neither enforces, such as an allowed
  region under `enforcementMode: audit`, is listed as `sovereignty_changed` (info).
- The AWS plan's residency refusal names `sovereignty.allowedRegions` and `deniedRegions`. It
  named a key that no contract has.

### Removed

- The kinds `agent_policy_denied_expanded` and `sovereignty_prohibit_expanded` of the JSON output.
  Only a contract that no schema accepts could give them.

### Upgrade notes

- `fluid diff --baseline --fail-on-breaking` now fails on these changes. It passed them before,
  but for a region taken off `allowedRegions`:
  - a model, a use case or a permission taken from AI systems, and a lower or a first
    `maxTokensPerDay` or `maxTokensPerRequest`;
  - under `enforcementMode: strict`, the default, any change of what `allowedRegions`,
    `jurisdiction`, `dataResidency` and `crossBorderTransfer` enforce, in either direction, and the
    step to or from `strict`;
  - in every mode, a change of what `deniedRegions` refuses, and of where the gateway's callers have
    to be.
- A first `sovereignty` block without a mode is strict, whatever else it holds, so it is breaking:
  each expose on a cloud has to name its region, and all the data has to lie in one jurisdiction
  unless the block says otherwise. That holds for a contract with local exposes only, too, since
  an environment's overlay may put them on a cloud.
- The other way round, a region taken off `allowedRegions` under `enforcementMode: audit` or
  `advisory` failed the gate before and passes it now: `fluid validate` only reports it there.
- The two contracts are compared as written. A rule or a binding that only an environment's overlay
  sets, and the value behind `{{ env.NAME }}`, are not seen.
