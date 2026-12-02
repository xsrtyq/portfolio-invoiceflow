"""Record the attempt generation observed by a publication reservation.

Revision ID: 0003_dispatch_generation
Revises: 0002_async_effects_deletion
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.engine import Connection


revision = "0003_dispatch_generation"
down_revision = "0002_async_effects_deletion"
branch_labels = None
depends_on = None

_TABLE = "queue_publication"
_COLUMN = "reserved_attempt_no"
_GENERATION_SHAPE = ("integer", False, None)
_BASE_COLUMNS = {
    "id": ("uuid", True, None),
    "invoice_id": ("uuid", True, None),
    "processing_intent_id": ("uuid", True, None),
    "publication_sequence": ("integer", True, None),
    "publication_token": ("uuid", True, None),
    "state": ("character varying(16)", True, "'reserved'::character varying"),
    "created_at": ("timestamp with time zone", True, "now()"),
    "published_at": ("timestamp with time zone", False, None),
    "completed_at": ("timestamp with time zone", False, None),
}
# PostgreSQL 18's deparsed 0002 contracts, independent of current metadata.
# attnotnull alone also describes NOT VALID constraints with existing NULLs.
_CONSTRAINTS = {
    **{
        f"queue_publication_{column}_not_null": f"NOT NULL {column}"
        for column, (_, required, _) in _BASE_COLUMNS.items()
        if required
    },
    "pk_queue_publication": "PRIMARY KEY (id)",
    "uq_queue_publication_intent_sequence": "UNIQUE (processing_intent_id, publication_sequence)",
    "uq_queue_publication_token": "UNIQUE (publication_token)",
    "fk_queue_publication_same_invoice_intent": (
        "FOREIGN KEY (invoice_id, processing_intent_id) "
        "REFERENCES processing_intent(invoice_id, id) ON DELETE RESTRICT"
    ),
    "ck_queue_publication_publication_sequence": "CHECK (publication_sequence > 0)",
    "ck_queue_publication_state": (
        "CHECK (state::text = ANY (ARRAY['reserved'::character varying, "
        "'published'::character varying, 'failed'::character varying]::text[]))"
    ),
    "ck_queue_publication_state_timestamp_shape": (
        "CHECK (state::text = 'reserved'::text AND published_at IS NULL AND completed_at IS NULL "
        "OR state::text = 'published'::text AND published_at IS NOT NULL AND completed_at IS NOT NULL "
        "OR state::text = 'failed'::text AND published_at IS NULL AND completed_at IS NOT NULL)"
    ),
    "ck_queue_publication_published_chronology": "CHECK (published_at IS NULL OR published_at >= created_at)",
    "ck_queue_publication_completed_chronology": "CHECK (completed_at IS NULL OR completed_at >= created_at)",
}
_INDEXES = {
    "pk_queue_publication": (True, "(id)"),
    "uq_queue_publication_intent_sequence": (True, "(processing_intent_id, publication_sequence)"),
    "uq_queue_publication_token": (True, "(publication_token)"),
    "ix_queue_publication_intent_chronology": (False, "(processing_intent_id, created_at, publication_sequence)"),
    "ix_queue_publication_recovery": (
        False,
        "(state, created_at, id) WHERE ((state)::text = ANY "
        "((ARRAY['reserved'::character varying, 'failed'::character varying])::text[]))",
    ),
}


def _refuse(reason: str) -> None:
    raise RuntimeError(f"{revision}: {reason}")


def _relation(connection: Connection, schema: str, name: str) -> tuple[int, str]:
    row = connection.execute(sa.text("""
        SELECT c.oid, format('%I.%I', n.nspname, c.relname) AS qualified
        FROM pg_catalog.pg_class AS c
        JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
        WHERE c.oid = pg_catalog.to_regclass(:name) AND n.nspname = :schema
          AND c.relkind = 'r' AND c.relpersistence = 'p' AND NOT c.relispartition
    """), {"schema": schema, "name": name}).one_or_none()
    if row is None:
        _refuse(f"{name} does not resolve to an ordinary table in the target schema")
    return row.oid, row.qualified


def _locked_tables(connection: Connection, marker: str) -> tuple[str, int, int, str]:
    connection.exec_driver_sql("SET LOCAL lock_timeout = '2s'")
    schema = connection.exec_driver_sql("SELECT current_schema()").scalar_one()
    if schema is None:
        _refuse("no target schema is selected")
    marker_oid, marker_table = _relation(connection, schema, "alembic_version")
    publication_oid, publication = _relation(connection, schema, _TABLE)
    intent_oid, intent = _relation(connection, schema, "processing_intent")

    # Keep the inspected relation and its FK target stable through ALTER/commit.
    connection.exec_driver_sql(f"LOCK TABLE {publication} IN ACCESS EXCLUSIVE MODE")
    connection.exec_driver_sql(f"LOCK TABLE {marker_table}, {intent} IN ACCESS SHARE MODE")
    for name, oid in (("alembic_version", marker_oid), (_TABLE, publication_oid), ("processing_intent", intent_oid)):
        if _relation(connection, schema, name)[0] != oid:
            _refuse(f"{name} changed identity during migration in the target schema")
    markers = connection.exec_driver_sql(f"SELECT version_num FROM {marker_table}").scalars().all()
    if markers != [marker]:
        _refuse(f"expected {marker} as the only Alembic marker in the target schema")
    return schema, publication_oid, intent_oid, publication


def _check_columns(connection: Connection, publication_oid: int) -> bool:
    rows = connection.execute(sa.text("""
        SELECT a.attname, pg_catalog.format_type(a.atttypid, a.atttypmod) AS data_type,
               a.attnotnull, pg_catalog.pg_get_expr(d.adbin, d.adrelid) AS default_expr,
               a.attidentity, a.attgenerated, a.attcollation = t.typcollation AS default_collation
        FROM pg_catalog.pg_attribute AS a
        JOIN pg_catalog.pg_type AS t ON t.oid = a.atttypid
        LEFT JOIN pg_catalog.pg_attrdef AS d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
        WHERE a.attrelid = :oid AND a.attnum > 0 AND NOT a.attisdropped
    """), {"oid": publication_oid}).mappings().all()
    columns = {}
    for row in rows:
        name = row["attname"]
        if row["attidentity"] or row["attgenerated"] or not row["default_collation"]:
            _refuse(f"{name} has an unexpected identity, generated expression or collation")
        columns[name] = row["data_type"], row["attnotnull"], row["default_expr"]
    generation = columns.pop(_COLUMN, None)
    if generation is not None and generation != _GENERATION_SHAPE:
        _refuse(f"{_COLUMN} must be a nullable integer with no default")
    if columns != _BASE_COLUMNS:
        _refuse("queue_publication columns differ from the 0002 authority")
    return generation is not None


def _check_authority(connection: Connection, publication_oid: int, intent_oid: int, publication: str) -> None:
    params = {"oid": publication_oid}
    constraints = connection.execute(sa.text("""
        SELECT conname, convalidated, conenforced, confrelid,
               pg_catalog.pg_get_constraintdef(oid, true) AS definition
        FROM pg_catalog.pg_constraint WHERE conrelid = :oid
    """), params).mappings().all()
    definitions = {row["conname"]: row["definition"] for row in constraints}
    if definitions != _CONSTRAINTS or any(
        not row["convalidated"] or not row["conenforced"] or row["confrelid"] not in (0, intent_oid)
        for row in constraints
    ):
        _refuse("queue_publication constraints differ from the 0002 authority")

    indexes = connection.execute(sa.text("""
        SELECT c.relname, i.indisvalid AND i.indisready AND i.indislive AS usable,
               pg_catalog.pg_get_indexdef(i.indexrelid) AS definition
        FROM pg_catalog.pg_index AS i JOIN pg_catalog.pg_class AS c ON c.oid = i.indexrelid
        WHERE i.indrelid = :oid
    """), params).mappings().all()
    expected_indexes = {
        name: f"CREATE {'UNIQUE ' if unique else ''}INDEX {name} ON {publication} USING btree {definition}"
        for name, (unique, definition) in _INDEXES.items()
    }
    if (
        {row["relname"]: row["definition"] for row in indexes} != expected_indexes
        or any(not row["usable"] for row in indexes)
    ):
        _refuse("queue_publication indexes differ from the 0002 authority")

    has_other_writers = connection.execute(sa.text("""
        SELECT c.relrowsecurity OR c.relforcerowsecurity OR c.relhasrules
          OR EXISTS (SELECT FROM pg_catalog.pg_trigger
                     WHERE tgrelid = c.oid AND (NOT tgisinternal OR tgenabled <> 'O'))
          OR EXISTS (SELECT FROM pg_catalog.pg_policy WHERE polrelid = c.oid)
          OR EXISTS (SELECT FROM pg_catalog.pg_inherits WHERE c.oid IN (inhrelid, inhparent))
        FROM pg_catalog.pg_class AS c WHERE c.oid = :oid
    """), params).scalar_one()
    if has_other_writers:
        _refuse("queue_publication has unexpected triggers, policies, rules or inheritance")


def upgrade() -> None:
    connection = op.get_bind()
    schema, oid, intent_oid, publication = _locked_tables(connection, down_revision)
    _check_authority(connection, oid, intent_oid, publication)
    if not _check_columns(connection, oid):
        op.add_column(_TABLE, sa.Column(_COLUMN, sa.Integer()), schema=schema)
        return
    if connection.exec_driver_sql(
        f"SELECT EXISTS (SELECT FROM {publication} WHERE reserved_attempt_no IS NOT NULL)"
    ).scalar_one():
        _refuse(f"{_COLUMN} contains values at {down_revision} without verified provenance")


def downgrade() -> None:
    connection = op.get_bind()
    schema, oid, intent_oid, publication = _locked_tables(connection, revision)
    _check_authority(connection, oid, intent_oid, publication)
    if not _check_columns(connection, oid):
        _refuse(f"{_COLUMN} is missing at {revision}")
    # This restores the historical schema and intentionally discards provenance.
    op.drop_column(_TABLE, _COLUMN, schema=schema)
