# Oracle Sales History (SH) sample schema

Source: https://github.com/oracle-samples/db-sample-schemas, path
`sales_history/`.  Licence: MIT.

Pulled: `sh_create.sql`, `sh_populate.sql`, and the three under-1 MB
CSV files (`promotions.csv` 56 KB, `times.csv` 440 KB,
`supplementary_demographics.csv` 702 KB).  The appended ``LOAD
'<file>' INTO <table> FORMAT CSV SKIP 1`` directives at the end of
`sh_populate.sql` use sqlingpl's own loader to populate those tables
-- the stock Oracle install drives SQL*Loader externally.

Omitted the big CSVs: `sales.csv` (74 MB), `customers.csv` (12 MB),
`costs.csv` (2.6 MB).  Those stay out of git so the suite doesn't
carry them; add them next to this README and append matching
`LOAD` lines to populate CUSTOMERS, COSTS, SALES locally.

Three inline-INSERT tables (CHANNELS 5, COUNTRIES 35, PRODUCTS 72)
plus three CSV-loaded tables (PROMOTIONS 503, TIMES 1826,
SUPPLEMENTARY_DEMOGRAPHICS 4500); the three remaining big tables
stay empty until their CSVs are added.
