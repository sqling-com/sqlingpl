# Corpus

Public Oracle-dialect SQL scripts, kept here so the test suite can run them
end-to-end on every build and flag regressions.  Each subdirectory is a
single corpus with its own README naming the source and licence; nothing
from a licence that forbids redistribution lands here.

Pulled in on purpose rather than scraped: a 10,000-script corpus becomes a
drag the suite nobody runs, so the picks are tight -- each one earns its
place by covering an Oracle idiom not already exercised by the hand-written
tests.

The runner lives at `tests/test_corpus.py`.  It is marked `slow`, so a plain
`pytest -q` skips it; `pytest -q -m slow -k corpus` runs the lot.

## Baselines

`samples/corpus/baselines.json` holds the expected error count per script.
A regression (count went up) fails the test; an improvement (count went
down) also fails, with the message pointing the user at updating the
baseline.  Keeps a change that fixes one Oracle idiom honest about any
others it broke.
