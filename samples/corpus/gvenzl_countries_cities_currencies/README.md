# gvenzl_countries_cities_currencies

Source: https://github.com/gvenzl/sample-data, path `countries_cities_currencies` (hyphens).
Licence: CC-BY 4.0 (Gerald Venzl).  Attribution: see sources above.

Pulled: `install.sql` only.  `install.oracle.sql` is a two-liner that sets
NLS_DATE_FORMAT and `@install.sql`; the former is accepted-and-ignored by
sqlingpl, the latter is a SQL*Plus script include that references the
filesystem.  Running the inner script directly matches what Oracle does.
