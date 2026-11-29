"""Entry point for running the package directly.

This has to cope with two different invocations that look alike but are not:

    python -m sqlingpl        imports sqlingpl.__main__ *as part of the package*,
                             so ``__package__`` is "sqlingpl" and a relative
                             import works.

    python sqlingpl           treats the directory as a script, runs this file
    python sqlingpl/__main__.py   as top-level "__main__" with no package at all,
                             putting *this* directory on sys.path rather than
                             the project root.  A relative import then fails
                             with "attempted relative import with no known
                             parent package".

The second form is the one people reach for out of habit, so both are
supported: when there is no package context, put the project root on sys.path
and import absolutely.
"""

import os
import sys

if __package__ in (None, ""):
    sys.path.insert(
        0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from sqlingpl.cli import main
else:
    from .cli import main

if __name__ == "__main__":
    sys.exit(main())
