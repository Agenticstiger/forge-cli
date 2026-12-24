# Vendored OpenMetadata schemas

What OpenMetadata accepts in `PUT /api/v1/tables`: `api/data/createTable.json` and every file it
refers to. The tests validate the body `fluid publish --target openmetadata` sends against it.

- Version: OpenMetadata 2.1.2, tag `2.1.2-release`, commit `6818e729e4f0ff4f9cc59d7b128f64ae9a440627`
- Source: https://github.com/open-metadata/OpenMetadata/tree/2.1.2-release/openmetadata-spec/src/main/resources/json/schema
- Licence: Apache-2.0
- Fetched on 2026-12-24, unmodified. `tests/build_runners/test_openmetadata_table_request.py`
  checks the hashes below.

| File | SHA-256 |
|---|---|
| `api/data/createTable.json` | `35dd09d769c7ce18b3e21a69b9703e61f19e9dac3284ef64d3bd8a5a68f39b8f` |
| `entity/data/table.json` | `1ef1adfa21c3a78ec7dc6cbd2efcae65fa3c371d3b1980dc92dc0065551a7525` |
| `tests/customMetric.json` | `5caa4efd384b3020eabb550aa6585dd6a7af1fb4412de9f889d65f9ff7c0fb78` |
| `type/assetCertification.json` | `67297766a4c065764279dd6dbb43f1f632f9ddbb77105cee1038a09b860f726f` |
| `type/basic.json` | `12f4c220672cddd52ca74477d2942ee10a8527385b2839b78ea78dded366a261` |
| `type/dynamicSamplingConfig.json` | `44430fdad5242444cfa8bbbb7a009b69201596c85151d3efe1dfc11bd2c9881a` |
| `type/entityReference.json` | `1d874c18557888688b253a5a0291c632aaec5dc1c2ae4ddd772d20c9d28e2a12` |
| `type/entityReferenceList.json` | `9fb8905768a943bfeed08f60aa86da9015c5770a40c4c96734e7e3af407e5065` |
| `type/lifeCycle.json` | `512747aed2ec6a13b5087b1a2cb5d412cd7affb8aa982c32fd95f44b38c53ce1` |
| `type/samplingConfig.json` | `fc7690b2c69a32746c34fb51e18f3bf1c96ac5349fade8aaf5089e3e48b14052` |
| `type/staticSamplingConfig.json` | `26cd6c51c0d205d4f35f423a0e2dfd79ab7fbd2d50a6c380d3e2a5d37ff53eff` |
| `type/tableExecutionSource.json` | `259fe602354dd8fc91dbbaadeec70f0ad165a98f8bfd385fe0a18abfc4b51630` |
| `type/tableSharding.json` | `ef7c93e01c9f8564ff906d9a90ef972219daf5c0ecd3b4ddabc9cf804c6192e5` |
| `type/tagLabel.json` | `ea8bc4354c0643544caa5660169e6ae5cdc54e62439e1aaf3f053dd1377a0394` |
| `type/tagLabelMetadata.json` | `17d4b1d1dc59ca19eeac28caa6a5dd4a8c6097482b40afef2833366b32caea8a` |
| `type/tagLabelRecognizerMetadata.json` | `e80c89bf5a9994334b462b8ada304dc12021cc776bd05a6088e142a901d49055` |

## Refreshing

Download the same files from a newer release tag, update this file, and run
`tests/build_runners/test_openmetadata_table_request.py`. A release that refuses the body is a
real finding: fix the request, not the schema.
