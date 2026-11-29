# Oracle Order Entry (OE) sample schema

Source: https://github.com/oracle-samples/db-sample-schemas, path
`order_entry/`.  Licence: MIT.

Pulled: the core DDL + a subset of the data loaders, concatenated in
Oracle's canonical load order into one `install.sql`:
`oe_cre.sql` (types, tables, triggers), `oe_idx.sql`, `oe_views.sql`,
`oe_comnt.sql`, then the English-only data loads in dependency order
(`oe_p_whs.sql`, `oe_p_cus.sql`, `oe_p_pi.sql`, `oe_p_itm.sql`,
`oe_p_inv.sql`, `oe_p_ord.sql`).  Omitted the install drivers, the
XML / XDB plumbing, the 20+ translated `oe_p_*.sql` files, and the
Pro*COBOL ``.dat`` / ``.ctl`` SQL*Loader pairs.

OE is an object-relational schema: `cust_address_typ`,
`phone_list_typ`, nested tables, varrays.  sqlingpl records those as
types but can't yet instantiate them, so the tables that *are*
object tables stay empty.  What loads today: `inventories` (1112),
`order_items` (665).  Expand `expected_rows.json` as types-in-tables
support lands.

## Local edits to the sources

* Baked `DEFINE vrs = v3` -- the file originally had `DEFINE vrs = &1`
  and expected a positional argument on the `@-call` line.
* `@&vscript` directives (that would run `ccus_v3.sql`, `cwhs_v3.sql`,
  `cord_v3.sql`) remain and are no-ops here; they're the object-
  instance helper scripts which don't live in the corpus.
* `oe_p_cus.sql` was ISO-8859-1 (German / French customer names).
  Converted to UTF-8 in-place.
