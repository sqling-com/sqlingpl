"""Applications: the schemas a body of Oracle code is written for, and the
copies of them that exist.

An Oracle application is rarely one schema.  Its code names several --
``PURCH.TBLLEASES``, ``STOCKS.CONTRACTS_V``, ``LEDGER.PKG_X.F(...)`` -- and expects
them to be there together.  A manifest says which they are and how each is
built, and lists the *instances*: the places a copy of the whole set lives,
each on an engine of its own.

    {
      "application": "APPCO",
      "schemas": {
        "STOCKS": {"scripts": ["stocks.ddl"]},
        "PURCH": {"scripts": ["purch.ddl"], "default": true},
        "PDMS": {}
      },
      "load_order": ["STOCKS", "PURCH"],
      "after_load": ["roles.sql"],
      "instances": {
        "test":  {"engine": "sqlite",   "database": "~/data/appco.db"},
        "pg":    {"engine": "postgres", "server": "postgresql://127.0.0.1/appco"},
        "maria": {"engine": "mariadb",  "server": "mariadb://sqling@127.0.0.1",
                  "prefix": "appco_test"}
      }
    }

Code keeps the names it was written with.  An instance's *schema map* says
where each one physically is: a schema of the instance's Postgres database
under its own name, an attached file on SQLite, and on MariaDB -- where a
schema is a database of the whole server -- a database named for the
instance, ``appco_test__purch``, so that two copies on one server never share
a PURCH.

Paths in the manifest are relative to the manifest's own folder.  Passwords
never go in it: a server URL names host and user, and the password comes
from the engine's environment variable (SQLINGPL_MARIADB_PASSWORD, or
libpq's PGPASSWORD / ~/.pgpass).
"""

from __future__ import annotations

import json
import os
import re
from typing import Dict, List, Optional

ENGINES = ("sqlite", "duckdb", "postgres", "mariadb", "oracle")

_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_$#]*$")
_PREFIX = re.compile(r"^[a-z][a-z0-9_]*$")
# MariaDB database names are at most 64 characters, and the catalog's name
# (sqlingpl_sys_<database>) has to fit too.
_LONGEST_PHYSICAL = 64 - len("sqlingpl_sys_")


class ManifestError(ValueError):
    """The manifest cannot be used as written; the message says why."""


class SchemaDef:
    """One schema of the application, and the scripts that build it."""

    def __init__(self, name, scripts=(), default=False):
        self.name = name
        self.scripts = list(scripts)
        self.default = default

    def __repr__(self):
        return "SchemaDef(%r, scripts=%r, default=%r)" % (
            self.name, self.scripts, self.default)


class Instance:
    """A copy of the application's schemas, on one engine."""

    def __init__(self, application, name, engine, server=None, database=None,
                 prefix=None):
        self.application = application
        self.name = name
        self.engine = engine
        self.server = server
        self.database = database
        self.prefix = prefix

    def physical(self, schema):
        """Where schema ``schema`` lives in this instance, by the name the
        engine knows it under."""
        logical = schema.strip('"').upper()
        if self.prefix:
            return "%s__%s" % (self.prefix, logical.lower())
        return logical.lower()

    def schema_map(self) -> Dict[str, str]:
        """``{LOGICAL: physical}`` for every schema of the application."""
        return {name: self.physical(name) for name in self.application.schemas}

    def target(self):
        """The ``database`` string an Interpreter opens this instance with."""
        if self.engine in ("sqlite", "duckdb"):
            return self.database
        if self.engine in ("postgres", "oracle"):
            return self.server
        # MariaDB: the server, in the default schema's database.
        return "%s/%s" % (self.server.rstrip("/"),
                          self.physical(self.application.default_schema))

    def open(self, **interpreter_options):
        """An Interpreter on this instance, every schema of the application
        made, and the session in the default schema."""
        from .interpreter import Interpreter
        mapped = self.schema_map() if self.engine == "mariadb" and self.prefix else None
        interpreter = Interpreter(database=self.target(), db_engine=self.engine,
                                  schema_map=mapped, **interpreter_options)
        default = self.application.default_schema
        for schema in self.application.schemas:
            if schema != default:
                interpreter.engine.create_schema(schema)
        if self.engine != "mariadb":
            # On MariaDB the session opened in the default schema's database.
            # Elsewhere that schema has to be made, and made current.
            interpreter.engine.create_schema(default)
        # The application's schemas are expected, not news: no "Schema X
        # created." on every open.
        engine = interpreter.engine
        engine.created_schemas[:] = [n for n in engine.created_schemas
                                     if n.upper() not in self.application.schemas]
        interpreter.run_source("ALTER SESSION SET CURRENT_SCHEMA = %s;" % default)
        if interpreter_options.get("capture_output"):
            interpreter.take_output()          # "Session altered."
        return interpreter

    def load(self, interpreter, progress=None):
        """Build the application's schemas in this instance from their
        scripts: each schema's in load order with that schema current, so an
        unqualified CREATE lands in it, then ``after_load`` from the default
        schema.  Run the way an import is: substitution off, triggers off,
        and past errors -- each one counted against its script.

        Every script is checked for before anything runs: a load that stops
        half-way for a missing file is worse than one that does not start.
        Returns a LoadReport.
        """
        app = self.application
        steps = [(schema, path) for schema in app.load_order
                 for path in app.schemas[schema].scripts]
        steps += [(app.default_schema, path) for path in app.after_load]
        missing = [path for _, path in steps if not os.path.isfile(path)]
        if missing:
            raise ManifestError("cannot load %s: no such file%s %s"
                                % (app.name, "s" if len(missing) > 1 else "",
                                   ", ".join(missing)))
        report = LoadReport(app, self)
        interpreter.run_source("SET DEFINE OFF\nSET TRIGGERS OFF\nSET FEEDBACK OFF\n"
                               "WHENEVER SQLERROR CONTINUE\n")
        try:
            for number, (schema, path) in enumerate(steps, 1):
                if progress:
                    progress("[%d/%d] %s  %s" % (number, len(steps), schema,
                                                 os.path.basename(path)))
                interpreter.run_source("ALTER SESSION SET CURRENT_SCHEMA = %s;" % schema)
                report.steps.append(_run_script(interpreter, schema, path))
                if progress:
                    progress("        %s" % report.steps[-1].summary())
        finally:
            interpreter.run_source("ALTER SESSION SET CURRENT_SCHEMA = %s;\n"
                                   "SET TRIGGERS ON\nSET FEEDBACK ON\n"
                                   "WHENEVER SQLERROR EXIT\n"
                                   % app.default_schema)
            interpreter.engine.commit()
        return report

    def drop(self):
        """Remove this instance's schemas, and sqlingpl's record of them, so
        a load can start from nothing.  Irreversible: the data goes."""
        if self.engine in ("sqlite", "duckdb"):
            if self.database in (None, ":memory:"):
                return
            from .sql_engine import default_system_database
            folder = os.path.dirname(self.database)
            stem = os.path.splitext(os.path.basename(self.database))[0]
            doomed = [self.database, default_system_database(self.database)]
            doomed += [os.path.join(folder, "%s_%s.db" % (stem, schema.lower()))
                       for schema in self.application.schemas]
            for path in doomed:
                for suffix in ("", "-wal", "-shm", "-journal"):
                    if os.path.exists(path + suffix):
                        os.remove(path + suffix)
            return
        if self.engine == "mariadb":
            from .mariadb import MariaDbAdapter, catalog_for
            connection = MariaDbAdapter.connect(self.server)
            try:
                for physical in self.schema_map().values():
                    for name in (physical, catalog_for(physical)):
                        connection.execute("DROP DATABASE IF EXISTS `%s`"
                                           % name.replace("`", "``"))
            finally:
                connection.close()
            return
        # Postgres: the instance is its own database, sqlingpl's schema in it.
        from .sql_engine import SYSTEM_SCHEMA
        import psycopg
        with psycopg.connect(self.server, autocommit=True) as connection:
            for name in list(self.schema_map().values()) + [SYSTEM_SCHEMA]:
                connection.execute('DROP SCHEMA IF EXISTS "%s" CASCADE'
                                   % name.replace('"', '""'))

    def __repr__(self):
        return "Instance(%r, engine=%r)" % (self.name, self.engine)


class LoadStep:
    """One script of a load: where it went, how long it took, what failed."""

    def __init__(self, schema, path, seconds, errors, samples):
        self.schema = schema
        self.path = path
        self.seconds = seconds
        self.errors = errors
        self.samples = samples              # [(line, message)], the first few

    def summary(self):
        return "%.1fs, %s" % (self.seconds, "no errors" if not self.errors else
                              "%d error%s" % (self.errors, "" if self.errors == 1 else "s"))


class LoadReport:
    """What a load did, script by script."""

    def __init__(self, application, instance):
        self.application = application
        self.instance = instance
        self.steps = []

    @property
    def errors(self):
        return sum(step.errors for step in self.steps)

    def text(self):
        lines = ["Loaded %s into instance %s (%s): %d script%s, %s."
                 % (self.application.name, self.instance.name, self.instance.engine,
                    len(self.steps), "" if len(self.steps) == 1 else "s",
                    "no errors" if not self.errors else "%d errors" % self.errors)]
        for step in self.steps:
            if step.errors:
                lines.append("  %s  %s: %d error%s" % (
                    step.schema, os.path.basename(step.path), step.errors,
                    "" if step.errors == 1 else "s"))
                for line, message in step.samples[:3]:
                    lines.append("      line %s: %s" % (line or "?", message))
        return "\n".join(lines)


# Scripts bigger than this run a statement-bounded piece at a time (an INSERT
# dump); smaller ones are parsed whole.  The CLI's own threshold.
STREAM_ABOVE = 200 * 1000 * 1000


def _run_script(interpreter, schema, path):
    import time
    from .errors import PlsqlError, PlsqlSyntaxError
    interpreter.continued_errors = 0
    interpreter.continued_error_samples = []
    started = time.monotonic()
    failures, samples = 0, []
    interpreter.script_dir = os.path.dirname(path)

    def run(text, first_line=1):
        nonlocal failures
        try:
            program = interpreter.parse_source(text, path, first_line, True)
            interpreter.run_program(program)
        except (PlsqlError, PlsqlSyntaxError) as exc:
            # Stopped the piece (a syntax error the parser could not step
            # past): counted, and the load goes on with the next one.
            failures += 1
            if len(samples) < 20:
                samples.append((getattr(exc, "line", None), str(exc).splitlines()[0][:300]))

    if os.path.getsize(path) > STREAM_ABOVE:
        from .script_stream import script_pieces
        with open(path, "r", encoding="utf-8", errors="replace", newline="") as handle:
            for first_line, text in script_pieces(handle):
                run(text, first_line)
    else:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            run(handle.read())
    interpreter.engine.commit()
    return LoadStep(schema, path, time.monotonic() - started,
                    interpreter.continued_errors + failures,
                    interpreter.continued_error_samples + samples)


class Application:
    """A manifest, read and checked."""

    def __init__(self, name, schemas, load_order, after_load, instances, path=None):
        self.name = name
        self.schemas = schemas                   # {NAME: SchemaDef}, in order
        self.load_order = load_order             # [NAME]
        self.after_load = after_load             # [path]
        self.instances = instances               # {name: Instance}
        self.path = path

    @property
    def default_schema(self):
        return next(s.name for s in self.schemas.values() if s.default)

    def instance(self, name=None) -> Instance:
        """The named instance -- or, when there is only one, that one."""
        if name is None:
            name = getattr(self, "default_instance", None)
        if name is None:
            if len(self.instances) == 1:
                return next(iter(self.instances.values()))
            raise ManifestError(
                "%s has %d instances; name one (%s)"
                % (self.name, len(self.instances), ", ".join(self.instances) or "none"))
        try:
            return self.instances[name]
        except KeyError:
            raise ManifestError("%s has no instance %r (it has %s)"
                                % (self.name, name, ", ".join(self.instances) or "none"))

    def scripts_in_order(self) -> List[str]:
        """Every build script, schema by schema in load order, then the
        ones that span schemas."""
        out = []
        for name in self.load_order:
            out.extend(self.schemas[name].scripts)
        return out + list(self.after_load)


def load(path) -> Application:
    """Read and check the manifest at ``path``."""
    path = os.path.abspath(os.path.expanduser(path))
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except OSError as exc:
        raise ManifestError("cannot read %s: %s" % (path, exc.strerror or exc))
    except json.JSONDecodeError as exc:
        raise ManifestError("%s is not valid JSON: %s (line %d)"
                            % (path, exc.msg, exc.lineno))
    return from_dict(data, os.path.dirname(path), path)


def from_dict(data, folder=".", path=None) -> Application:
    """An Application from a manifest already parsed; relative paths are
    taken from ``folder``."""
    if not isinstance(data, dict):
        raise ManifestError("a manifest is a JSON object")
    name = data.get("application")
    if not isinstance(name, str) or not name.strip():
        raise ManifestError('"application" must name the application')

    def resolve(file):
        if not isinstance(file, str) or not file:
            raise ManifestError("a script must be a file name, not %r" % (file,))
        return os.path.normpath(os.path.join(folder, os.path.expanduser(file)))

    raw_schemas = data.get("schemas")
    if not isinstance(raw_schemas, dict) or not raw_schemas:
        raise ManifestError('"schemas" must list at least one schema')
    schemas = {}
    for schema_name, spec in raw_schemas.items():
        if not _NAME.match(schema_name):
            raise ManifestError("%r is not a schema name" % schema_name)
        key = schema_name.upper()
        if key in schemas:
            raise ManifestError("schema %s is listed twice" % key)
        spec = spec or {}
        if not isinstance(spec, dict):
            raise ManifestError("schema %s: expected an object" % key)
        unknown = set(spec) - {"scripts", "default"}
        if unknown:
            raise ManifestError("schema %s: unknown setting %s"
                                % (key, ", ".join(sorted(unknown))))
        scripts = spec.get("scripts", [])
        if not isinstance(scripts, list):
            raise ManifestError("schema %s: \"scripts\" must be a list" % key)
        schemas[key] = SchemaDef(key, [resolve(s) for s in scripts],
                                 bool(spec.get("default", False)))
    defaults = [s.name for s in schemas.values() if s.default]
    if len(defaults) > 1:
        raise ManifestError("only one schema can be the default (%s are)"
                            % ", ".join(defaults))
    if not defaults:
        next(iter(schemas.values())).default = True

    load_order = data.get("load_order")
    if load_order is None:
        load_order = list(schemas)
    if not isinstance(load_order, list):
        raise ManifestError('"load_order" must be a list of schema names')
    load_order = [str(n).upper() for n in load_order]
    for schema_name in load_order:
        if schema_name not in schemas:
            raise ManifestError("load_order names %s, which is not in \"schemas\""
                                % schema_name)
    if len(set(load_order)) != len(load_order):
        raise ManifestError("load_order names a schema twice")
    # A schema with scripts left out of the order would silently not be built.
    missing = [s.name for s in schemas.values() if s.scripts and s.name not in load_order]
    if missing:
        raise ManifestError("load_order leaves out %s, which %s scripts"
                            % (", ".join(missing), "has" if len(missing) == 1 else "have"))

    after_load = data.get("after_load", [])
    if not isinstance(after_load, list):
        raise ManifestError('"after_load" must be a list of scripts')
    after_load = [resolve(s) for s in after_load]

    unknown = set(data) - {"application", "description", "schemas", "load_order",
                           "after_load", "instances", "default_instance"}
    if unknown:
        raise ManifestError("unknown setting %s" % ", ".join(sorted(unknown)))

    app = Application(name.strip(), schemas, load_order, after_load, {}, path)
    raw_instances = data.get("instances", {})
    if not isinstance(raw_instances, dict):
        raise ManifestError('"instances" must be an object')
    for instance_name, spec in raw_instances.items():
        app.instances[instance_name] = _instance(app, instance_name, spec, folder)
    default_instance = data.get("default_instance")
    if default_instance is not None:
        if default_instance not in app.instances:
            raise ManifestError("default_instance %r is not an instance" % default_instance)
        # The one to use when the caller names none (see the CLI's --instance).
        app.default_instance = default_instance
    else:
        app.default_instance = None
    return app


def _instance(app, name, spec, folder):
    if not isinstance(spec, dict):
        raise ManifestError("instance %s: expected an object" % name)
    engine = str(spec.get("engine", "")).lower()
    if engine not in ENGINES:
        raise ManifestError("instance %s: engine must be one of %s"
                            % (name, ", ".join(ENGINES)))
    unknown = set(spec) - {"engine", "server", "database", "prefix", "bundle"}
    if unknown:
        raise ManifestError("instance %s: unknown setting %s"
                            % (name, ", ".join(sorted(unknown))))
    if "bundle" in spec:
        raise ManifestError("instance %s: \"bundle\" instances are not supported yet; "
                            "give a SQLite \"database\" file" % name)
    prefix = spec.get("prefix")
    if engine in ("sqlite", "duckdb"):
        database = spec.get("database")
        if not isinstance(database, str) or not database:
            raise ManifestError("instance %s: a %s instance needs a \"database\" file"
                                % (name, engine))
        if prefix:
            raise ManifestError("instance %s: \"prefix\" is for a shared server; "
                                "a %s instance is its own file" % (name, engine))
        if database != ":memory:":
            database = os.path.normpath(os.path.join(folder, os.path.expanduser(database)))
        return Instance(app, name, engine, database=database)
    server = spec.get("server")
    if engine == "oracle":
        # An Oracle connection string as SQL*Plus writes it, not a URL:
        # user/password@host:port/service.  Its schemas are Oracle users and
        # keep their own names, so there is no prefix -- and nothing here
        # makes them: a site that points an application at its own Oracle
        # already has them.
        if not isinstance(server, str) or "@" not in server:
            raise ManifestError(
                "instance %s: an oracle instance needs a \"server\" connection "
                "string -- user/password@host:port/service" % name)
        if prefix:
            raise ManifestError(
                "instance %s: an Oracle instance's schemas are Oracle users and keep "
                "their own names, so it takes no \"prefix\"" % name)
        return Instance(app, name, engine, server=server)
    if not isinstance(server, str) or "://" not in server:
        raise ManifestError("instance %s: a %s instance needs a \"server\" URL"
                            % (name, engine))
    if engine == "postgres" and prefix:
        raise ManifestError(
            "instance %s: give a Postgres instance a database of its own rather than "
            "a prefix -- its schemas then keep their Oracle names" % name)
    if prefix is not None:
        if not isinstance(prefix, str) or not _PREFIX.match(prefix):
            raise ManifestError("instance %s: prefix %r must be lower-case letters, "
                                "digits and _" % (name, prefix))
    instance = Instance(app, name, engine, server=server, prefix=prefix)
    for schema in app.schemas:
        if len(instance.physical(schema)) > _LONGEST_PHYSICAL:
            raise ManifestError("instance %s: %s would be longer than MariaDB allows "
                                "(%d characters); use a shorter prefix"
                                % (name, instance.physical(schema), _LONGEST_PHYSICAL))
    return instance
