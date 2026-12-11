from typing import Any

from sqlalchemy import Engine, MetaData, String, Table, event
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    ORMExecuteState,
    Session,
    mapped_column,
    sessionmaker,
    with_loader_criteria,
)

from membership_management.data.config import settings
from membership_management.data.pooled_engine import create_pooled_engine
from membership_management.data.tenancy import church_id_for_insert, current_church_id_or_none
from membership_management.data.tenant_keys import make_tenant_keys

engine: Engine = create_pooled_engine(
    settings,
    connect_args={
        # libpq's connect timeout. Without it a connect that gets no answer (e.g. localhost
        # resolving to an unreachable ::1) hangs forever instead of failing.
        "connect_timeout": settings.db_connect_timeout_seconds,
        # Server-side session settings, in milliseconds, applied to every pooled connection.
        "options": (
            f"-c statement_timeout={settings.db_query_timeout_seconds * 1000}"
            f" -c idle_in_transaction_session_timeout="
            f"{settings.db_idle_in_transaction_timeout_seconds * 1000}"
        ),
    },
)

MembershipSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class MemberManagementBase(DeclarativeBase):
    """Base of every tenant table (multi-tenancy spec, rule 23): each row belongs to one church.

    `church_id` is NOT NULL with no database default. The Python-side default is the current church
    (`data/tenancy.py`), so an insert made inside a church's context needs no `church_id`, whether it
    goes through the ORM or a Core `insert()`, and one made outside any context fails loudly.
    """

    metadata = MetaData(naming_convention=NAMING_CONVENTION)

    church_id: Mapped[str] = mapped_column(String, default=church_id_for_insert)

    def __init_subclass__(cls, **kwargs: Any) -> None:  # noqa: ANN401
        super().__init_subclass__(**kwargs)
        table = cls.__dict__.get("__table__")
        if isinstance(table, Table):
            # Composite foreign keys and per-church uniques, for every model (data/tenant_keys.py).
            make_tenant_keys(table)


@event.listens_for(Session, "do_orm_execute")
def _filter_by_current_church(state: ORMExecuteState) -> None:
    """Every ORM SELECT, UPDATE and DELETE on a tenant model only sees the current church's rows
    (rule 26, the application's layer). Lazy loads go through here too. With no current church the
    criteria compares with NULL, which `church_id NOT NULL` never matches: no rows, not all of them."""
    if state.is_column_load or not (state.is_select or state.is_update or state.is_delete):
        return
    church_id = current_church_id_or_none()
    state.statement = state.statement.options(
        with_loader_criteria(
            MemberManagementBase, lambda cls: cls.church_id == church_id, include_aliases=True
        )
    )


class NonTenantBase(DeclarativeBase):
    """For the tables that are not tenant data (`churches`): same metadata, so Alembic sees them, but
    none of the tenant columns and keys."""

    metadata = MemberManagementBase.metadata
