# scripts/

Operational utilities that sit alongside the interpreter but are not
part of the package itself. Nothing here is imported by sqlingpl at
runtime; these are tools you run from the command line.

## shorten-ddl.py

A quote-aware statement splitter for Oracle DDL exports. Keeps every
non-INSERT statement verbatim and the first N INSERTs per target
table, dropping the rest.

Why it's here: a naive line-wise filter mangles rows whose values
contain embedded newlines — Oracle exports strings verbatim, so a
`DESCRIPTION` column reading `'line 1\nline 2'` spans two source
lines. Chopping on a line boundary leaves a half-INSERT with
unbalanced quotes and every parser downstream reads the file wrong
from that point on. This splitter tracks `'...'` strings (with the
Oracle `''` escape), `"..."` quoted idents, `--` and `/* ... */`
comments, and ends a statement only at a `;` or a lone `/` outside
all of them.

Streams line by line so a multi-gigabyte export stays well under RAM;
prints a status line every two seconds (configurable with
`--progress-seconds`) with bytes processed, throughput, statements
seen, kept, dropped, and distinct tables touched.

Usage:

    python3 scripts/shorten-ddl.py full-export.ddl shortened.ddl \
        --per-table 500

Then feed the output through the CLI:

    sqling --engine sqlite --database app.sqlite shortened.ddl
