"""Cares as the API sends them: the detail with its stream, shared by every route that returns one."""

from datetime import date, datetime

from sqlalchemy.orm import Session

from membership_management.api.access import viewable_people
from membership_management.api.care_access import CareContext
from membership_management.api.care_log import entry_schemas, source_schema
from membership_management.api.jwt_auth import has_permission
from membership_management.api.schemas.care_cases import (
    CareCaseDetailSchema,
    CareCheckInSuggestionSchema,
    CareLinkSchema,
    CareOwnerSchema,
    CarePrayerSummarySchema,
    CareStreamDeletedSchema,
    CareStreamEntrySchema,
    CareStreamEventSchema,
    CareStreamItemSchema,
    CareWhoSchema,
)
from membership_management.api.schemas.care_log import CareLogAuthorSchema, CareLogPersonSchema
from membership_management.data.care.case_services import (
    CHECK_IN_SUGGESTION_DAYS,
    care_events,
    care_links,
    check_in_state,
    deleted_entry_stubs,
    is_manager,
    is_unread,
    last_read_at,
    stream_entries,
)
from membership_management.data.care.models import CareCase, CareCaseLink, CareStatus
from membership_management.data.care.services import source_refs
from membership_management.data.small_groups.results import PersonKey, person_key


def _link_schemas(db: Session, ctx: CareContext, links: list[CareCaseLink]) -> list[CareLinkSchema]:
    refs = source_refs(db, links)
    schemas: list[CareLinkSchema] = []
    for link in links:
        ref = refs[link.id]
        source = source_schema(ref, ctx)
        opens = source.visible and not source.gone
        schemas.append(
            CareLinkSchema(
                id=link.id,
                kind=link.source_kind.value,
                source=source,
                member_id=link.source_member_id if opens else None,
                guest_id=link.source_guest_id if opens else None,
                conversation_id=link.source_conversation_id if opens else None,
                created_at=link.created_at,
            )
        )
    return schemas


def care_detail(
    db: Session, ctx: CareContext, care: CareCase, *, now: datetime, today: date, can_open: bool = True
) -> CareCaseDetailSchema:
    """The care as the caller sees it, with its stream (rule 29): the entries inside it they see, a stub for
    each deleted one, and the events, newest first. The caller has already been shown to open it (or has
    just lost that by their own write: `can_open` false)."""
    user_id = ctx.claims.sub
    keys: list[PersonKey] = [person_key(p.member_id, p.guest_id) for p in care.people]
    viewable = viewable_people(db, ctx.claims, set(keys), ctx.member_scope, ctx.guest_scope)
    entries = stream_entries(db, ctx.viewer, care.id)
    entry_items = entry_schemas(db, ctx, entries, now=now)
    items: list[CareStreamItemSchema] = [
        CareStreamEntrySchema(at=entry.created_at, entry=schema)
        for entry, schema in zip(entries, entry_items, strict=True)
    ]
    items.extend(
        CareStreamDeletedSchema(at=created_at, entry_id=entry_id, occurred_on=occurred_on)
        for entry_id, occurred_on, created_at in deleted_entry_stubs(db, ctx.viewer, care.id)
    )
    items.extend(
        CareStreamEventSchema(
            id=event.id,
            at=event.created_at,
            kind=event.kind.value,
            data=event.data,
            by=CareWhoSchema(
                member_id=event.by_member_id,
                name=event.by_member.name if event.by_member is not None else None,
            ),
        )
        for event in care_events(db, care.id)
    )
    items.sort(key=lambda item: item.at, reverse=True)

    read_at = last_read_at(db, care.id, user_id)
    update = has_permission(ctx.claims, "care", "update")
    linked = ctx.member is not None
    prayer = None
    if care.prayer_summary is not None and care.prayer_summary_at is not None:
        prayer = CarePrayerSummarySchema(
            text=care.prayer_summary,
            shared_by=CareLogAuthorSchema(
                member_id=care.prayer_summary_by.id, name=care.prayer_summary_by.name
            )
            if care.prayer_summary_by is not None
            else None,
            shared_at=care.prayer_summary_at,
        )
    return CareCaseDetailSchema(
        id=care.id,
        title=care.title,
        description=care.description,
        others=care.others,
        status=care.status,
        urgent=care.urgent,
        visibility=care.visibility,
        next_check_in_on=care.next_check_in_on,
        check_in=check_in_state(care.next_check_in_on, today),
        people=[
            CareLogPersonSchema(
                member_id=p.member_id,
                guest_id=p.guest_id,
                name=(p.member.name if p.member is not None else p.guest.name if p.guest is not None else ""),
                viewable=person_key(p.member_id, p.guest_id) in viewable,
            )
            for p in care.people
        ],
        owners=[
            CareOwnerSchema(member_id=o.member_id, name=o.member.name, added_at=o.added_at)
            for o in care.owners
        ],
        needs_owner=not care.owners,
        prayer_summary=prayer,
        started_by=CareLogAuthorSchema(member_id=care.started_by_member_id, name=care.started_by.name),
        created_at=care.created_at,
        last_activity_at=care.last_activity_at,
        closed_at=care.closed_at,
        closing_note=care.closing_note,
        links=_link_schemas(db, ctx, care_links(db, care.id)),
        stream=items,
        unread=is_unread(care, read_at, user_id),
        last_read_at=read_at,
        can_open=can_open,
        can_manage=update and is_manager(ctx.viewer, care),
        can_update=update and linked,
        can_take=update
        and linked
        and not care.owners
        and care.status != CareStatus.CLOSED
        and not (ctx.member is not None and any(p.member_id == ctx.member.id for p in care.people)),
        check_in_suggestion_days=CareCheckInSuggestionSchema(**CHECK_IN_SUGGESTION_DAYS),
    )
