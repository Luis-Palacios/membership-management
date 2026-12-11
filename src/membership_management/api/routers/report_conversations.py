from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Path, Query, Response, status
from pydantic import AwareDatetime

from membership_management.api.access import (
    SmallGroupScope,
    SmallGroupScopeDep,
    comment_side,
    conversation_access,
    conversation_group_ids,
    draft_viewer,
    report_visible_to,
    viewable_people,
)
from membership_management.api.care_access import CareContext, CareContextDep
from membership_management.api.current_member import CurrentMemberDep
from membership_management.api.dependencies import MembersSessionDep
from membership_management.api.jwt_auth import (
    AuthClaims,
    CurrentClaimsDep,
    get_current_claims,
    has_permission,
    require_permission,
)
from membership_management.api.rate_limit import default_user_rate_limit, rate_limit
from membership_management.api.schemas.care_log import CareLogPersonSchema
from membership_management.api.schemas.person import PersonSchema
from membership_management.api.schemas.report_conversations import (
    AttendanceAnchorSchema,
    CareLogAnchorSchema,
    CommentAuthorSchema,
    CommentBodySchema,
    ConversationBadgeSchema,
    ConversationCommentSchema,
    ConversationCountsSchema,
    ConversationPersonSchema,
    ConversationSummarySchema,
    ConversationThreadSchema,
    GuestAttendanceAnchorSchema,
    InboxCareLogEntrySchema,
    InboxCountsSchema,
    InboxGroupSchema,
    InboxItemSchema,
    InboxLastCommentSchema,
    InboxReportSchema,
    InboxSchema,
    MarkAllReadSchema,
    ReportConversationsSchema,
    ResolveBodySchema,
    SectionAnchorSchema,
)
from membership_management.api.tenant import get_church_context
from membership_management.data.care.access_rules import CareLogViewer
from membership_management.data.members.models import Member
from membership_management.data.small_groups.conversation_services import (
    CommentDeletedError,
    ConversationAnchor,
    ConversationNotFoundError,
    ConversationRaceError,
    InboxTab,
    MemberNotOnReportError,
    NotYourCommentError,
    SectionEmptyError,
    StaleThreadError,
    add_comment,
    build_thread,
    delete_comment,
    edit_comment,
    get_badge,
    get_comment,
    get_conversation,
    get_inbox,
    get_report_anchor_conversation,
    get_report_conversations,
    mark_all_read,
    mark_read,
    reopen,
    resolve,
)
from membership_management.data.small_groups.models import (
    ReportConversation,
    ReportConversationComment,
    ReportSection,
    ReportStatus,
    SmallGroupReport,
)
from membership_management.data.small_groups.results import (
    ConversationPerson,
    ConversationThread,
    InboxRow,
    PersonKey,
)
from membership_management.data.small_groups.services import get_report
from membership_management.worker.fast_path import run_fast_path

# No prefix: the routes live under both /small-group-reports/{id}/... and /report-conversations.
# Everyone in the report's observation audience can use them (no new permission, spec rule 4):
# `smallGroupReports: view` gets you in, `conversation_access` (one report) or `conversation_group_ids`
# (the inbox) decides what you see.
router = APIRouter(
    tags=["report-conversations"],
    dependencies=[Depends(get_current_claims), Depends(get_church_context), Depends(default_user_rate_limit)],
)

# Every route but the sidebar badge (`/report-conversations/counts` answers 0 instead of 403).
_needs_reports_view = Depends(require_permission("smallGroupReports", "view"))


def require_inbox_access(claims: CurrentClaimsDep, ctx: CareContextDep) -> None:
    """The inbox and *Mark all read*: report threads need `smallGroupReports: view` with a small group
    scope (403 otherwise, as before); someone with `careLog: view` gets in for the care threads alone."""
    if has_permission(claims, "careLog", "view"):
        return
    if not has_permission(claims, "smallGroupReports", "view") or ctx.group_scope is None:
        raise HTTPException(status_code=403, detail="You don't have permission to do this.")


def _care_viewer(claims: AuthClaims, ctx: CareContext) -> CareLogViewer | None:
    """Care-sharing rule 23: the care threads are listed for whoever holds `careLog: view`."""
    return ctx.viewer if has_permission(claims, "careLog", "view") else None


def _care_reaches_group(ctx: CareContext, small_group_id: int | None) -> bool:
    """Care rule 52: care threads are filtered by a group only for a caller who reaches it (`careLog: all`,
    or the group is in their small group scope), as the care calendar's `groupId` filter."""
    if small_group_id is None or ctx.viewer.sees_all:
        return True
    return ctx.group_scope is not None and ctx.group_scope.includes(small_group_id)


STALE_THREAD_DETAIL = "There's a new comment since you opened this."


class StaleConversationHTTPError(HTTPException):
    """409 whose body also carries the current thread (`conversation`); see its handler in `main.py`."""

    def __init__(self, thread: ConversationThreadSchema) -> None:
        super().__init__(status_code=409, detail=STALE_THREAD_DETAIL)
        self.thread = thread


def _http_error(exc: Exception) -> HTTPException:
    """Map a conversation domain error to its HTTP error (the staff app matches on status and `detail`)."""
    if isinstance(exc, MemberNotOnReportError):
        return HTTPException(status_code=422, detail="That person has no attendance row on this report.")
    if isinstance(exc, SectionEmptyError):
        return HTTPException(status_code=422, detail="This section is empty.")
    if isinstance(exc, ConversationNotFoundError):
        return HTTPException(status_code=404, detail="No conversation yet.")
    if isinstance(exc, NotYourCommentError):
        return HTTPException(status_code=403, detail="That's not your comment.")
    if isinstance(exc, CommentDeletedError):
        return HTTPException(status_code=409, detail="That comment was deleted.")
    if isinstance(exc, ConversationRaceError):
        return HTTPException(
            status_code=409, detail="Someone else just started this conversation. Try again."
        )
    raise exc


def _report_or_404(
    db: MembersSessionDep, report_id: int, claims: AuthClaims, scope: SmallGroupScope
) -> SmallGroupReport:
    """The report when the caller is in its audience: 404 outside the scope, 403 outside the audience."""
    report = get_report(db, report_id, None if scope.full else scope.group_ids)
    if report is None or not report_visible_to(report, scope, draft_viewer(db, scope)):
        raise HTTPException(status_code=404, detail=f"Small group report with ID {report_id} not found.")
    conversation_access(report, claims, scope)
    return report


def _linked_member(member: Member | None) -> Member:
    """Rule 5: every write needs a linked member (reading doesn't)."""
    if member is None:
        raise HTTPException(status_code=409, detail="Link your account to a member to comment.")
    return member


def _conversation_or_404(
    db: MembersSessionDep, conversation_id: int, claims: AuthClaims, scope: SmallGroupScope
) -> ReportConversation:
    conversation = get_conversation(db, conversation_id)
    if conversation is None or not scope.includes(conversation.report.small_group_id):
        raise HTTPException(status_code=404, detail=f"Conversation with ID {conversation_id} not found.")
    conversation_access(conversation.report, claims, scope)
    return conversation


def _anchor(
    member_id: int | None, guest_id: int | None, section: ReportSection | None
) -> AttendanceAnchorSchema | GuestAttendanceAnchorSchema | SectionAnchorSchema:
    """The API anchor of a thread: a member, a guest or a section (the database allows exactly one)."""
    if section is not None:
        return SectionAnchorSchema(key=section)
    if member_id is not None:
        return AttendanceAnchorSchema(member_id=member_id)
    if guest_id is not None:
        return GuestAttendanceAnchorSchema(guest_id=guest_id)
    raise ValueError("A conversation has neither a member, a guest nor a section.")


def _person(person: ConversationPerson | None) -> PersonSchema | None:
    return PersonSchema(type=person.type, id=person.id, name=person.name) if person is not None else None


def thread_schema(thread: ConversationThread) -> ConversationThreadSchema:
    return ConversationThreadSchema(
        id=thread.id,
        anchor=CareLogAnchorSchema(care_log_entry_id=thread.care_log_entry_id)
        if thread.care_log_entry_id is not None
        else _anchor(thread.member_id, thread.guest_id, thread.section),
        person=_person(thread.person),
        status=thread.status,
        resolved_by=ConversationPersonSchema(
            member_id=thread.resolved_by.member_id, name=thread.resolved_by.name
        )
        if thread.resolved_by is not None
        else None,
        resolved_at=thread.resolved_at,
        first_unread_comment_id=thread.first_unread_comment_id,
        comments=[
            ConversationCommentSchema(
                id=c.id,
                author=CommentAuthorSchema(
                    member_id=c.author.member_id, name=c.author.name, side=c.author.side
                ),
                body=c.body,
                created_at=c.created_at,
                edited_at=c.edited_at,
                deleted=c.deleted,
                mine=c.mine,
            )
            for c in thread.comments
        ],
    )


@router.get(
    "/small-group-reports/{report_id}/conversations",
    name="list_report_conversations",
    description="A report's threads with the row indicators: comment count, unread and needs my reply",
    dependencies=[_needs_reports_view],
)
def get_report_conversation_summaries(
    report_id: int, db: MembersSessionDep, claims: CurrentClaimsDep, scope: SmallGroupScopeDep
) -> ReportConversationsSchema:
    report = _report_or_404(db, report_id, claims, scope)
    result = get_report_conversations(db, report.id, claims.sub, comment_side(claims))
    return ReportConversationsSchema(
        conversations=[
            ConversationSummarySchema(
                id=s.id,
                anchor=_anchor(s.member_id, s.guest_id, s.section),
                person=_person(s.person),
                status=s.status,
                comment_count=s.comment_count,
                unread=s.unread,
                needs_my_reply=s.needs_my_reply,
                last_comment_at=s.last_comment_at,
            )
            for s in result.conversations
        ],
        counts=ConversationCountsSchema(total=result.total, needs_my_reply=result.needs_my_reply),
    )


def _section_or_422(key: str) -> ReportSection:
    """The path's section key; checked here (not by FastAPI's enum) so the 422 names the section."""
    try:
        return ReportSection(key)
    except ValueError:
        raise HTTPException(status_code=422, detail=f"Unknown section {key!r}.") from None


SectionKey = Annotated[str, Path(json_schema_extra={"enum": [s.value for s in ReportSection]})]


def _anchor_thread(
    db: MembersSessionDep,
    report_id: int,
    anchor: ConversationAnchor,
    claims: AuthClaims,
    scope: SmallGroupScope,
) -> ConversationThreadSchema:
    report = _report_or_404(db, report_id, claims, scope)
    try:
        conversation = get_report_anchor_conversation(db, report.id, anchor)
    except (MemberNotOnReportError, ConversationNotFoundError) as exc:
        raise _http_error(exc) from exc
    return thread_schema(build_thread(db, conversation, claims.sub))


def _add_anchor_comment(
    db: MembersSessionDep,
    report_id: int,
    anchor: ConversationAnchor,
    body: CommentBodySchema,
    claims: AuthClaims,
    scope: SmallGroupScope,
    member: Member | None,
    background_tasks: BackgroundTasks,
) -> ConversationThreadSchema:
    report = _report_or_404(db, report_id, claims, scope)
    if report.status == ReportStatus.DRAFT:
        raise HTTPException(status_code=409, detail="Conversations can't start on a draft.")
    author = _linked_member(member)
    try:
        conversation, event_id = add_comment(
            db,
            report.id,
            anchor,
            user_id=claims.sub,
            author_member_id=author.id,
            side=comment_side(claims),
            body=body.body,
        )
    except (MemberNotOnReportError, SectionEmptyError, ConversationRaceError) as exc:
        raise _http_error(exc) from exc
    if event_id is not None:
        # Conversation emails, best-effort, after the response (Part 2, *Fast path*).
        background_tasks.add_task(run_fast_path, event_id)
    return thread_schema(build_thread(db, conversation, claims.sub))


# Declared before the `{member_id}` routes (`sections` isn't an int, but don't rely on that).
@router.get(
    "/small-group-reports/{report_id}/conversations/sections/{key}",
    name="get_report_section_conversation",
    description="A report section's thread; 404 `No conversation yet.` when nobody has commented",
    dependencies=[_needs_reports_view],
)
def get_report_section_conversation(
    report_id: int,
    key: SectionKey,
    db: MembersSessionDep,
    claims: CurrentClaimsDep,
    scope: SmallGroupScopeDep,
) -> ConversationThreadSchema:
    section = _section_or_422(key)
    return _anchor_thread(db, report_id, section, claims, scope)


@router.post(
    "/small-group-reports/{report_id}/conversations/sections/{key}/comments",
    name="add_report_section_conversation_comment",
    description="Comment on a section's thread: creates it (the section needs text), reopens if resolved",
    status_code=status.HTTP_201_CREATED,
    dependencies=[
        _needs_reports_view,
        Depends(rate_limit("30/minute", scope="add_report_conversation_comment")),
    ],
)
def post_report_section_conversation_comment(
    report_id: int,
    key: SectionKey,
    body: CommentBodySchema,
    db: MembersSessionDep,
    claims: CurrentClaimsDep,
    scope: SmallGroupScopeDep,
    member: CurrentMemberDep,
    background_tasks: BackgroundTasks,
) -> ConversationThreadSchema:
    section = _section_or_422(key)
    return _add_anchor_comment(db, report_id, section, body, claims, scope, member, background_tasks)


@router.get(
    "/small-group-reports/{report_id}/conversations/{member_id}",
    name="get_report_conversation",
    description="One person's thread on a report; 404 `No conversation yet.` when nobody has commented",
    dependencies=[_needs_reports_view],
)
def get_report_conversation(
    report_id: int,
    member_id: int,
    db: MembersSessionDep,
    claims: CurrentClaimsDep,
    scope: SmallGroupScopeDep,
) -> ConversationThreadSchema:
    return _anchor_thread(db, report_id, ("member", member_id), claims, scope)


@router.post(
    "/report-conversations/{conversation_id}/read",
    name="mark_report_conversation_read",
    description="Mark the thread read for the caller (opening the panel); never done by a GET",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[
        _needs_reports_view,
        Depends(rate_limit("120/minute", scope="mark_report_conversation_read")),
    ],
)
def post_report_conversation_read(
    conversation_id: int, db: MembersSessionDep, claims: CurrentClaimsDep, scope: SmallGroupScopeDep
) -> Response:
    conversation = _conversation_or_404(db, conversation_id, claims, scope)
    mark_read(db, conversation.id, claims.sub)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/small-group-reports/{report_id}/conversations/{member_id}/comments",
    name="add_report_conversation_comment",
    description="Add a comment to a person's thread: creates the thread, reopens it when resolved",
    status_code=status.HTTP_201_CREATED,
    dependencies=[
        _needs_reports_view,
        Depends(rate_limit("30/minute", scope="add_report_conversation_comment")),
    ],
)
def post_report_conversation_comment(
    report_id: int,
    member_id: int,
    body: CommentBodySchema,
    db: MembersSessionDep,
    claims: CurrentClaimsDep,
    scope: SmallGroupScopeDep,
    member: CurrentMemberDep,
    background_tasks: BackgroundTasks,
) -> ConversationThreadSchema:
    anchor: ConversationAnchor = ("member", member_id)
    return _add_anchor_comment(db, report_id, anchor, body, claims, scope, member, background_tasks)


@router.get(
    "/small-group-reports/{report_id}/conversations/guests/{guest_id}",
    name="get_report_guest_conversation",
    description="One guest's thread on a report; 404 `No conversation yet.` when nobody has commented",
    dependencies=[_needs_reports_view],
)
def get_report_guest_conversation(
    report_id: int,
    guest_id: int,
    db: MembersSessionDep,
    claims: CurrentClaimsDep,
    scope: SmallGroupScopeDep,
) -> ConversationThreadSchema:
    return _anchor_thread(db, report_id, ("guest", guest_id), claims, scope)


@router.post(
    "/small-group-reports/{report_id}/conversations/guests/{guest_id}/comments",
    name="add_report_guest_conversation_comment",
    description="Add a comment to a guest's thread: creates the thread, reopens it when resolved",
    status_code=status.HTTP_201_CREATED,
    dependencies=[
        _needs_reports_view,
        Depends(rate_limit("30/minute", scope="add_report_conversation_comment")),
    ],
)
def post_report_guest_conversation_comment(
    report_id: int,
    guest_id: int,
    body: CommentBodySchema,
    db: MembersSessionDep,
    claims: CurrentClaimsDep,
    scope: SmallGroupScopeDep,
    member: CurrentMemberDep,
    background_tasks: BackgroundTasks,
) -> ConversationThreadSchema:
    anchor: ConversationAnchor = ("guest", guest_id)
    return _add_anchor_comment(db, report_id, anchor, body, claims, scope, member, background_tasks)


def _comment_or_404(
    db: MembersSessionDep, comment_id: int, claims: AuthClaims, scope: SmallGroupScope
) -> ReportConversationComment:
    comment = get_comment(db, comment_id)
    if comment is None or not scope.includes(comment.conversation.report.small_group_id):
        raise HTTPException(status_code=404, detail=f"Comment with ID {comment_id} not found.")
    conversation_access(comment.conversation.report, claims, scope)
    return comment


@router.patch(
    "/report-conversation-comments/{comment_id}",
    name="edit_report_conversation_comment",
    description="Edit your own comment; the previous text is kept but never returned",
    dependencies=[
        _needs_reports_view,
        Depends(rate_limit("30/minute", scope="edit_report_conversation_comment")),
    ],
)
def patch_report_conversation_comment(
    comment_id: int,
    body: CommentBodySchema,
    db: MembersSessionDep,
    claims: CurrentClaimsDep,
    scope: SmallGroupScopeDep,
    member: CurrentMemberDep,
) -> ConversationThreadSchema:
    comment = _comment_or_404(db, comment_id, claims, scope)
    _linked_member(member)
    try:
        conversation = edit_comment(db, comment, user_id=claims.sub, body=body.body)
    except (NotYourCommentError, CommentDeletedError) as exc:
        raise _http_error(exc) from exc
    return thread_schema(build_thread(db, conversation, claims.sub))


@router.delete(
    "/report-conversation-comments/{comment_id}",
    name="delete_report_conversation_comment",
    description="Soft delete your own comment (idempotent); it shows as a stub, its text never returned",
    dependencies=[
        _needs_reports_view,
        Depends(rate_limit("20/minute", scope="delete_report_conversation_comment")),
    ],
)
def delete_report_conversation_comment(
    comment_id: int,
    db: MembersSessionDep,
    claims: CurrentClaimsDep,
    scope: SmallGroupScopeDep,
    member: CurrentMemberDep,
) -> ConversationThreadSchema:
    comment = _comment_or_404(db, comment_id, claims, scope)
    _linked_member(member)
    try:
        conversation = delete_comment(db, comment, user_id=claims.sub)
    except NotYourCommentError as exc:
        raise _http_error(exc) from exc
    return thread_schema(build_thread(db, conversation, claims.sub))


@router.post(
    "/report-conversations/{conversation_id}/resolve",
    name="resolve_report_conversation",
    description="Resolve the thread (idempotent); 409 with the current thread if a newer comment exists",
    dependencies=[_needs_reports_view, Depends(rate_limit("30/minute", scope="resolve_report_conversation"))],
)
def post_report_conversation_resolve(
    conversation_id: int,
    body: ResolveBodySchema,
    db: MembersSessionDep,
    claims: CurrentClaimsDep,
    scope: SmallGroupScopeDep,
    member: CurrentMemberDep,
) -> ConversationThreadSchema:
    conversation = _conversation_or_404(db, conversation_id, claims, scope)
    resolver = _linked_member(member)
    try:
        resolve(
            db,
            conversation,
            user_id=claims.sub,
            member_id=resolver.id,
            last_comment_id=body.last_comment_id,
        )
    except StaleThreadError:
        current = get_conversation(db, conversation_id) or conversation
        raise StaleConversationHTTPError(thread_schema(build_thread(db, current, claims.sub))) from None
    return thread_schema(build_thread(db, get_conversation(db, conversation_id) or conversation, claims.sub))


@router.post(
    "/report-conversations/{conversation_id}/reopen",
    name="reopen_report_conversation",
    description="Reopen a resolved thread (idempotent)",
    dependencies=[_needs_reports_view, Depends(rate_limit("30/minute", scope="reopen_report_conversation"))],
)
def post_report_conversation_reopen(
    conversation_id: int,
    db: MembersSessionDep,
    claims: CurrentClaimsDep,
    scope: SmallGroupScopeDep,
    member: CurrentMemberDep,
) -> ConversationThreadSchema:
    conversation = _conversation_or_404(db, conversation_id, claims, scope)
    _linked_member(member)
    reopen(db, conversation)
    return thread_schema(build_thread(db, get_conversation(db, conversation_id) or conversation, claims.sub))


# "counts" is declared before the inbox so it can never be read as a conversation id.
@router.get(
    "/report-conversations/counts",
    name="count_report_conversations_needing_reply",
    description=(
        "The sidebar badge: how many threads wait for the caller's reply, and whether any is unread"
        " (the dot); 0 and false outside the audience"
    ),
)
def get_report_conversation_counts(
    db: MembersSessionDep, claims: CurrentClaimsDep, ctx: CareContextDep
) -> ConversationBadgeSchema:
    badge = get_badge(
        db,
        group_ids=conversation_group_ids(claims, ctx.group_scope),
        user_id=claims.sub,
        my_side=comment_side(claims),
        care_viewer=_care_viewer(claims, ctx),
    )
    return ConversationBadgeSchema(needs_my_reply=badge.needs_my_reply, has_unread=badge.has_unread)


@router.post(
    "/report-conversations/read-all",
    name="mark_all_report_conversations_read",
    description=(
        "Mark every thread in the caller's inbox (and smallGroupId) read up to its latest activity;"
        " returns how many were unread"
    ),
    dependencies=[
        Depends(require_inbox_access),
        Depends(rate_limit("30/minute", scope="mark_all_report_conversations_read")),
    ],
)
def post_report_conversations_read_all(
    db: MembersSessionDep,
    claims: CurrentClaimsDep,
    ctx: CareContextDep,
    small_group_id: Annotated[int | None, Query(alias="smallGroupId")] = None,
) -> MarkAllReadSchema:
    # Reading needs no linked member (rule 5 is about comments). A group outside the audience marks
    # nothing, like the inbox shows nothing for it (no 404 that would confirm it exists).
    marked = mark_all_read(
        db,
        group_ids=conversation_group_ids(claims, ctx.group_scope),
        user_id=claims.sub,
        small_group_id=small_group_id,
        care_viewer=_care_viewer(claims, ctx),
        care_reaches_group=_care_reaches_group(ctx, small_group_id),
    )
    return MarkAllReadSchema(marked=marked)


@router.get(
    "/report-conversations",
    name="list_report_conversations_inbox",
    description="The inbox: threads across the groups the caller can see, newest first, with tab counts",
    dependencies=[Depends(require_inbox_access)],
)
def get_report_conversation_inbox(
    db: MembersSessionDep,
    claims: CurrentClaimsDep,
    ctx: CareContextDep,
    tab: InboxTab = "reply",
    small_group_id: Annotated[int | None, Query(alias="smallGroupId")] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 25,
    offset: Annotated[int, Query(ge=0)] = 0,
    resolved_since: Annotated[
        AwareDatetime | None,
        Query(
            alias="resolvedSince",
            description="Only with tab=resolved: threads resolved at or after this instant (offset required)",
        ),
    ] = None,
) -> InboxSchema:
    # Rule 15 (Part 1d): a period only means something on Resolved; elsewhere it's a caller bug, not a no-op.
    if resolved_since is not None and tab != "resolved":
        raise HTTPException(status_code=422, detail="resolvedSince only applies to the resolved tab.")
    page = get_inbox(
        db,
        group_ids=conversation_group_ids(claims, ctx.group_scope),
        user_id=claims.sub,
        my_side=comment_side(claims),
        tab=tab,
        small_group_id=small_group_id,
        limit=limit,
        offset=offset,
        resolved_since=resolved_since,
        care_viewer=_care_viewer(claims, ctx),
        care_reaches_group=_care_reaches_group(ctx, small_group_id),
    )
    # Tags rule 12: whose page the caller may open, looked up once for every care row on the page.
    care_people: set[PersonKey] = {
        (p.type, p.id) for i in page.items if i.care_log_entry is not None for p in i.care_log_entry.people
    }
    viewable = viewable_people(db, claims, care_people, ctx.member_scope, ctx.guest_scope)
    return InboxSchema(
        items=[_inbox_item(i, viewable) for i in page.items],
        counts=InboxCountsSchema(
            reply=page.counts.reply,
            open=page.counts.open,
            resolved=page.counts.resolved,
            unread=page.counts.unread,
        ),
        total=page.total,
    )


def _inbox_item(i: InboxRow, viewable: frozenset[PersonKey]) -> InboxItemSchema:
    care = i.care_log_entry
    return InboxItemSchema(
        id=i.id,
        status=i.status,
        needs_my_reply=i.needs_my_reply,
        unread=i.unread,
        anchor=CareLogAnchorSchema(care_log_entry_id=care.id)
        if care is not None
        else _anchor(
            i.member.member_id if i.member is not None else None,
            i.person.id if i.person is not None and i.person.type == "guest" else None,
            i.section,
        ),
        person=_person(i.person),
        group=InboxGroupSchema(
            id=i.group.id,
            name=i.group.name,
            closed=i.group.closed,
            audience=i.group.audience,
        )
        if i.group is not None
        else None,
        report=InboxReportSchema(id=i.report.id, meeting_date=i.report.meeting_date)
        if i.report is not None
        else None,
        care_log_entry=InboxCareLogEntrySchema(
            id=care.id,
            kind=care.kind,
            occurred_on=care.occurred_on,
            people=[
                CareLogPersonSchema(
                    member_id=p.id if p.type == "member" else None,
                    guest_id=p.id if p.type == "guest" else None,
                    name=p.name,
                    viewable=(p.type, p.id) in viewable,
                )
                for p in care.people
            ],
        )
        if care is not None
        else None,
        last_comment=InboxLastCommentSchema(
            author_name=i.last_comment.author_name,
            mine=i.last_comment.mine,
            deleted=i.last_comment.deleted,
            excerpt=i.last_comment.excerpt,
            created_at=i.last_comment.created_at,
        ),
        resolved_by=ConversationPersonSchema(member_id=i.resolved_by.member_id, name=i.resolved_by.name)
        if i.resolved_by is not None
        else None,
        comment_count=i.comment_count,
    )
