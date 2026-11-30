# SQLing Engine: Run PL/SQL

Run Oracle PL/SQL scripts from VS Code without Oracle. Open a `.sql` file and
press **Ctrl+Alt+R** (**Cmd+Alt+R** on a Mac), or click ▶ in the editor's title
bar. The script runs through [sqlingpl](https://github.com/sqling-com/sqlingpl),
an open-source PL/SQL interpreter, on SQLite, DuckDB, Postgres or MariaDB, and
what it prints appears in the **SQLing** output panel.

```sql
CREATE TABLE product (name VARCHAR2(20), price NUMBER);
INSERT INTO product VALUES ('Gizmo', 99.5);

BEGIN
  FOR p IN (SELECT name, price FROM product) LOOP
    DBMS_OUTPUT.PUT_LINE(p.name || ' ' || TO_CHAR(p.price, 'FM$9,990.00'));
  END LOOP;
END;
/
```

```
▶ shop.sql  (database: :memory:)
Table created.
1 row created.
Gizmo $99.50
✓ done in 0.3s
```

## Install

1. Download [sqlingpl-vscode.vsix](https://github.com/sqling-com/sqlingpl/releases/latest/download/sqlingpl-vscode.vsix).
2. In VS Code, open the Extensions view, click **…** at its top, choose
   **Install from VSIX…** and pick the file. Or, from a terminal:
   `code --install-extension sqlingpl-vscode.vsix`

## Requirements

Python 3.9 or newer and the engine:

```
pip install sqlingpl
```

If it is missing, the extension offers to install it with the Python
interpreter you have selected in VS Code.

## What it does

- **Run** (Ctrl+Alt+R): the selected text, or the whole file when nothing is
  selected. A selected PL/SQL block runs without its closing `/`.
- **Run PL/SQL File**: the whole file, even with a selection. A saved file runs
  from its own folder, so `@other.sql` and `@@other.sql` find their neighbours.
- **Errors are underlined** where they happened (`ORA-…` and `PLS-…`) and listed
  under Problems.
- **Stop** ends a script that runs too long.

All four are in the Command Palette under **SQLing**.

## Settings

| Setting | Default | |
|---|---|---|
| `sqlingpl.database` | `:memory:` | `:memory:` starts empty every run. A file such as `app.sqlite` or `app.duckdb` keeps tables and stored code between runs; a relative path is from the workspace folder. A server: `postgresql://user@host/db` or `mariadb://user@host/db`. |
| `sqlingpl.engine` | *(chosen for you)* | `sqlite`, `duckdb`, `postgres`, `mariadb` or `oracle`. The others need their driver: `pip install "sqlingpl[duckdb]"` and so on. |
| `sqlingpl.serverOutput` | `true` | Start with `SERVEROUTPUT ON`. |
| `sqlingpl.command` | *(found for you)* | How to start sqlingpl, when it is not found on its own — for example `C:\Python312\python.exe -m sqlingpl`. |
| `sqlingpl.extraArgs` | `[]` | More command-line arguments, e.g. `["--attach", "hr=hr.sqlite"]`. |
| `sqlingpl.clearOutput` | `true` | Clear the output panel before each run. |

Put `sqlingpl.database` in the workspace settings to give each project its own
database.

## Reporting problems

The extension and the engine are free and open source (MIT), without a
support agreement, but problem reports are welcome and read: please
[open an issue](https://github.com/sqling-com/sqlingpl/issues) with what you
ran and what happened. Try PL/SQL in the browser at the
[PL/SQL Playground](https://sqling.com/tools/plsql-playground.html).

Not affiliated with or endorsed by Oracle Corporation. Oracle and PL/SQL are
trademarks of Oracle and/or its affiliates.
