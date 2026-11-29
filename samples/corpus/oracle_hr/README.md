# Oracle HR sample schema

Source: https://github.com/oracle-samples/db-sample-schemas, path
`human_resources/`.  Licence: MIT (per the file headers in that repo).

Pulled files: `hr_create.sql`, `hr_populate.sql`, `hr_code.sql`.  Omitted:
`hr_install.sql` (expects a privileged user, PROMPT / ACCEPT prompts for
password + tablespace, SPOOL hr_install.log) and `hr_uninstall.sql`.

The corpus runner feeds these to the interpreter in order (create ->
populate -> code) as one script with `WHENEVER SQLERROR CONTINUE` prepended,
so a single early failure doesn't swallow the rest of the signal.
