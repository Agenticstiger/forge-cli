### Fixed

- A new `aws sso login` is seen at the next S3 access, also when the token folder holds more than 64
  files. Only the first 64 names were looked at, so forge could go on for up to 30 seconds without
  the new token.
