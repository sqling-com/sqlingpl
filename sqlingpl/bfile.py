"""BFILE: a pointer to a file outside the database, through a directory object.

In SQL a BFILE is the text ``DIRECTORY/file`` (BFILENAME builds it, a column
keeps it); in PL/SQL it is the same text with the two halves kept apart, so
DBMS_LOB.FILEOPEN, GETLENGTH and LOADBLOBFROMFILE can find the file.  A str
underneath, so a BFILE binds into a statement as the text it is in SQL.
"""


class BFile(str):
    __slots__ = ("directory", "filename")

    def __new__(cls, directory, filename):
        value = str.__new__(cls, "%s/%s" % (directory, filename))
        value.directory = directory
        value.filename = filename
        return value

    def __reduce__(self):
        return (BFile, (self.directory, self.filename))


def as_bfile(value):
    """A BFile from what a BFILE holds -- itself, or the text DIRECTORY/file
    read back from a table -- or None."""
    if value is None or isinstance(value, BFile):
        return value
    text = str(value)
    directory, slash, filename = text.partition("/")
    if not slash:
        return None
    return BFile(directory, filename)
