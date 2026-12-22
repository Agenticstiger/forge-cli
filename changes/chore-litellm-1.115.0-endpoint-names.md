### Changed

- **The list of endpoint names litellm reads covers litellm 1.115.0.** Its provider code holds
  one new name, `ANTHROPIC_ADMIN_API_BASE`. Only the litellm proxy's check of its recorded
  spend against Anthropic's bill reads it, and that check sends its own `ANTHROPIC_ADMIN_KEY`,
  so it is listed as a name that chooses no provider host. What a project dotenv file may set
  does not change.
