### Security

- **An option of an alert route or a maintenance plugin whose name ends in the word `pass`, `pat`,
  `pw`, `pwd` or `salt` is refused as a credential,** `db_pass` or `githubPat` for example. So is
  one that names a credential after an abbreviation in capitals, `JWTValue` or `HTTPAuthMode` for
  example. An option that is `true` or `false` is not one.
- A credential written into a source's `connection` is masked by its value in errors and run
  records, whatever characters it holds. One or two words of letters only, and a login inside a URL
  or a connection string, are left to the redactor's patterns.

### Upgrade notes

- If a contract is refused for such an option, take the value out of it. For an alert route, put it
  into the Airflow connection that the route names. A maintenance plugin reads its secrets itself.
  If the option holds no secret, give it another name.
