"""Care log conversations (care-sharing spec, Part 2): one thread per done entry outside a care, read by
exactly who sees the entry (care rule 8 with rule 3; `care_log_visible_condition`), so every route answers
404 outside it. The answers are the report conversations' (`ConversationThreadSchema`), the rules theirs."""

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Response, status

from membership_management.api.access import comment_side
from membership_management.api.care_access import CareContext, CareContextDep
from membership_management.api.coded_errors import CodedHTTPError
from membership_management.api.current_member import CurrentMemberDep
from membership_management.api.dependencies import MembersSessionDep
from membership_management.api.jwt_auth import get_current_claims, require_permission
from membership_management.api.rate_limit import default_user_rate_limit, rate_limit
from membership_management.api.routers.report_conversations import (
    StaleConversationHTTPError,
    thread_schema,
)
from membership_management.api.schemas.report_conversations import (
    CommentBodySchema,
    ConversationThreadSchema,
    ResolveBodySchema,
)
from membership_management.api.tenant import get_church_context
from membership_management.data.care.conversation_services import (
    ConversationRaceError,
    InsideCareError,
    NoConversationError,
    add_comment,
    build_thread,
    delete_comment,
    edit_comment,
    get_comment,
    get_conversation,
    get_entry_conversation,
    mark_read,
    reopen,
    resolve,
)
from membership_management.data.care.errors import CareLogInvalidError, EntryGoneError
from membership_management.data.care.models import CareLogConversation, CareLogConversationComment
from membership_management.data.care.services import entry_visible, get_entry
from membership_management.data.members.models import Member
from membership_management.data.small_groups.conversation_services import (
    CommentDeletedError,
    NotYourCommentError,
    StaleThreadError,
)
from membership_management.worker.fast_path import run_fast_path

# Everyone with a `careLog` permission gets in; the permission of each route and the entry's audience
# decide the rest. No new permission (rules 19, 20).
router = APIRouter(
    tags=["care-log-conversations"],
    dependencies=[Depends(get_current_claims), Depends(get_church_context), Depends(default_user_rate_limit)],
)

_can_create = Depends(require_permission("careLog", "create"))
_can_view = Depends(require_permission("careLog", "view"))

_ENTRY_NOT_FOUND = "Care log entry not found."


def _http_error(exc: Exception) -> HTTPException:
    """Map a conversation domain error to its HTTP error (the staff app matches on status and `code`)."""
    if isinstance(exc, CareLogInvalidError):
        return CodedHTTPError(422, exc.message, exc.code)
    if isinstance(exc, InsideCareError):
        return CodedHTTPError(
            409, "An entry inside a care has no conversation: use the care's stream.", "inside_care"
        )
    if isinstance(exc, NoConversationError):
        return CodedHTTPError(404, "No conversation yet.", "no_conversation")
    if isinstance(exc, EntryGoneError):
        return HTTPException(status_code=404, detail=_ENTRY_NOT_FOUND)
    if isinstance(exc, NotYourCommentError):
        return HTTPException(status_code=403, detail="That's not your comment.")
    if isinstance(exc, CommentDeletedError):
        return HTTPException(status_code=409, detail="That comment was deleted.")
    if isinstance(exc, ConversationRaceError):
        return HTTPException(
            status_code=409, detail="Someone else just started this conversation. Try again."
        )
    raise exc


def _linked_member(member: Member | None) -> Member:
    """Rule 20: every write needs a linked member (reading doesn't)."""
    if member is None:
        raise CodedHTTPError(409, "Link your account to a member to comment.", "link_member")
    return member


def _entry_or_404(db: MembersSessionDep, entry_id: int, ctx: CareContext) -> None:
    """The entry's audience, as the care log's own routes check it: 404 for a missing, deleted or hidden."""
    if get_entry(db, entry_id) is None or not entry_visible(db, ctx.viewer, entry_id):
        raise HTTPException(status_code=404, detail=_ENTRY_NOT_FOUND)


def _conversation_or_404(
    db: MembersSessionDep, conversation_id: int, ctx: CareContext
) -> CareLogConversation:
    conversation = get_conversation(db, conversation_id)
    if (
        conversation is None
        or conversation.entry.deleted_at is not None
        or not entry_visible(db, ctx.viewer, conversation.care_log_entry_id)
    ):
        raise HTTPException(status_code=404, detail=f"Conversation with ID {conversation_id} not found.")
    return conversation


def _comment_or_404(db: MembersSessionDep, comment_id: int, ctx: CareContext) -> CareLogConversationComment:
    comment = get_comment(db, comment_id)
    if (
        comment is None
        or comment.conversation.entry.deleted_at is not None
        or not entry_visible(db, ctx.viewer, comment.conversation.care_log_entry_id)
    ):
        raise HTTPException(status_code=404, detail=f"Comment with ID {comment_id} not found.")
    return comment


@router.get(
    "/care-log/{entry_id}/conversation",
    name="get_care_log_conversation",
    description="The entry's thread; 404 `no_conversation` when nobody has commented",
    dependencies=[_can_view],
)
def get_care_log_conversation(
    entry_id: int, db: MembersSessionDep, ctx: CareContextDep
) -> ConversationThreadSchema:
    _entry_or_404(db, entry_id, ctx)
    conversation = get_entry_conversation(db, entry_id)
    if conversation is None:
        raise _http_error(NoConversationError())
    return thread_schema(build_thread(db, conversation, ctx.claims.sub))


@router.post(
    "/care-log/{entry_id}/conversation/comments",
    name="add_care_log_conversation_comment",
    description=(
        "Comment on the entry's thread: creates it (the entry must be done and outside a care),"
        " reopens it if resolved"
    ),
    status_code=status.HTTP_201_CREATED,
    dependencies=[
        _can_create,
        Depends(rate_limit("30/minute", scope="add_care_log_conversation_comment")),
    ],
)
def post_care_log_conversation_comment(
    entry_id: int,
    body: CommentBodySchema,
    db: MembersSessionDep,
    ctx: CareContextDep,
    member: CurrentMemberDep,
    background_tasks: BackgroundTasks,
) -> ConversationThreadSchema:
    _entry_or_404(db, entry_id, ctx)
    author = _linked_member(member)
    try:
        conversation, event_id = add_comment(
            db,
            entry_id,
            user_id=ctx.claims.sub,
            author_member_id=author.id,
            side=comment_side(ctx.claims),
            body=body.body,
        )
    except (CareLogInvalidError, InsideCareError, ConversationRaceError, EntryGoneError) as exc:
        raise _http_error(exc) from exc
    if event_id is not None:
        # Comment notifications, best-effort, after the response.
        background_tasks.add_task(run_fast_path, event_id)
    return thread_schema(build_thread(db, conversation, ctx.claims.sub))


@router.post(
    "/care-log-conversations/{conversation_id}/read",
    name="mark_care_log_conversation_read",
    description="Mark the thread read for the caller (opening the page); never done by a GET",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[_can_view, Depends(rate_limit("120/minute", scope="mark_care_log_conversation_read"))],
)
def post_care_log_conversation_read(
    conversation_id: int, db: MembersSessionDep, ctx: CareContextDep
) -> Response:
    conversation = _conversation_or_404(db, conversation_id, ctx)
    mark_read(db, conversation.id, ctx.claims.sub)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.patch(
    "/care-log-conversation-comments/{comment_id}",
    name="edit_care_log_conversation_comment",
    description="Edit your own comment; the previous text is kept but never returned",
    dependencies=[
        _can_create,
        Depends(rate_limit("30/minute", scope="edit_care_log_conversation_comment")),
    ],
)
def patch_care_log_conversation_comment(
    comment_id: int,
    body: CommentBodySchema,
    db: MembersSessionDep,
    ctx: CareContextDep,
    member: CurrentMemberDep,
) -> ConversationThreadSchema:
    comment = _comment_or_404(db, comment_id, ctx)
    _linked_member(member)
    try:
        conversation = edit_comment(db, comment, user_id=ctx.claims.sub, body=body.body)
    except (NotYourCommentError, CommentDeletedError) as exc:
        raise _http_error(exc) from exc
    return thread_schema(build_thread(db, conversation, ctx.claims.sub))


@router.delete(
    "/care-log-conversation-comments/{comment_id}",
    name="delete_care_log_conversation_comment",
    description="Soft delete your own comment (idempotent); it shows as a stub, its text never returned",
    dependencies=[
        _can_create,
        Depends(rate_limit("20/minute", scope="delete_care_log_conversation_comment")),
    ],
)
def delete_care_log_conversation_comment(
    comment_id: int, db: MembersSessionDep, ctx: CareContextDep, member: CurrentMemberDep
) -> ConversationThreadSchema:
    comment = _comment_or_404(db, comment_id, ctx)
    _linked_member(member)
    try:
        conversation = delete_comment(db, comment, user_id=ctx.claims.sub)
    except NotYourCommentError as exc:
        raise _http_error(exc) from exc
    return thread_schema(build_thread(db, conversation, ctx.claims.sub))


@router.post(
    "/care-log-conversations/{conversation_id}/resolve",
    name="resolve_care_log_conversation",
    description="Resolve the thread (idempotent); 409 with the current thread if a newer comment exists",
    dependencies=[_can_view, Depends(rate_limit("30/minute", scope="resolve_care_log_conversation"))],
)
def post_care_log_conversation_resolve(
    conversation_id: int,
    body: ResolveBodySchema,
    db: MembersSessionDep,
    ctx: CareContextDep,
    member: CurrentMemberDep,
) -> ConversationThreadSchema:
    conversation = _conversation_or_404(db, conversation_id, ctx)
    resolver = _linked_member(member)
    try:
        resolve(
            db,
            conversation,
            user_id=ctx.claims.sub,
            member_id=resolver.id,
            last_comment_id=body.last_comment_id,
        )
    except StaleThreadError:
        current = get_conversation(db, conversation_id) or conversation
        raise StaleConversationHTTPError(thread_schema(build_thread(db, current, ctx.claims.sub))) from None
    current = get_conversation(db, conversation_id) or conversation
    return thread_schema(build_thread(db, current, ctx.claims.sub))


@router.post(
    "/care-log-conversations/{conversation_id}/reopen",
    name="reopen_care_log_conversation",
    description="Reopen a resolved thread (idempotent)",
    dependencies=[_can_view, Depends(rate_limit("30/minute", scope="reopen_care_log_conversation"))],
)
def post_care_log_conversation_reopen(
    conversation_id: int, db: MembersSessionDep, ctx: CareContextDep, member: CurrentMemberDep
) -> ConversationThreadSchema:
    conversation = _conversation_or_404(db, conversation_id, ctx)
    _linked_member(member)
    reopen(db, conversation)
    current = get_conversation(db, conversation_id) or conversation
    return thread_schema(build_thread(db, current, ctx.claims.sub))
