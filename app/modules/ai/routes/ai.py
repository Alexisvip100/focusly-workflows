from fastapi import APIRouter, HTTPException, Depends, BackgroundTasks, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from typing import Any
import asyncio
import httpx
import logging
import re
import uuid
from app.errors import UserError, stream_error, without_stream_errors

logger = logging.getLogger(__name__)

from app.config import settings
from app.database import get_db
from sqlalchemy.ext.asyncio import AsyncSession
from app.routes.common import get_current_user_id
from app.models import Conversation, Message

from app.modules.user.repository import UsersRepository
from app.modules.task.repository import TasksRepository
from app.modules.workspace.repository import WorkspacesRepository
from app.modules.canvas.services.canvas_text import document_canvases_text
from app.modules.ai.repository import ConversationRepository, MessageRepository

from app.modules.ai.services.chat_payload import build_history, has_attachments
from app.modules.ai.services.context_builder import (
    AIContext,
    build_context,
    to_user_time,
    user_zone,
    get_calendar_items,
    one_shot_context,
    roadmap_block,
)
from app.modules.ai.services.focusly_ai import (
    UsageTrailer,
    focusly_ai_headers,
    total_tokens,
)
from app.modules.ai.services.router import LIGHT_MODEL, pick_model
from app.modules.ai.services.memory import extract_and_save_memory, worth_extracting
from app.modules.ai.services.summarizer import check_and_summarize
from app.modules.ai.services.action_parser import extract_actions, strip_action_tag
from app.modules.ai.services.editor_blocks import (
    editor_message_preview,
    strip_editor_blocks,
)
from app.modules.billing.plans import ai_cost_micros, is_editor_request, is_pro
from app.modules.billing.services.usage_service import (
    AIUse,
    add_ai_cost,
    give_back_ai_use,
    take_ai_use,
)
from app.modules.user.domain.entities.user import User

router = APIRouter(prefix="/ai", tags=["ai"])


class MessageSchema(BaseModel):
    role: str
    content: str


class ChatRequestSchema(BaseModel):
    messages: list[MessageSchema]
    task: dict[str, Any] | None = None
    model: str | None = None
    conversationId: str | None = None
    contextType: str | None = None
    contextId: str | None = None
    # Live, client-supplied document text (e.g. the note currently open in
    # the editor, including unsaved keystrokes) — distinct from
    # contextType="workspace", which only sees whatever was last persisted
    # to the Workspace row in the DB.
    document_context: str | None = None
    clientTime: str | None = None
    timeZone: str | None = None
    # Workspace editor assistant: a new conversation (no conversationId) is
    # linked to this document, and GET /ai/workspaces/{id}/conversation finds
    # it again, so each document keeps one thread.
    workspaceId: str | None = None
    conversationTitle: str | None = None
    # False for one-shot utilities (the editor's rewrite menu): no
    # conversation is created and nothing is saved to the history.
    persist: bool = True


async def background_post_chat_tasks(
    user_id: str,
    conversation_id: str,
    user_message: str,
    assistant_message: str,
    db: AsyncSession,
    token_usage: int = 0,
    extract_memory: bool = True,
):
    try:
        # Save assistant message
        ast_msg = Message(
            id=str(uuid.uuid4()),
            conversationId=conversation_id,
            role="assistant",
            content=assistant_message,
            tokenUsage=token_usage,
        )
        msg_repo = MessageRepository(db)
        await msg_repo.create(ast_msg)
        await db.commit()

        # Memory extraction: only for messages that may tell something about
        # the user (see worth_extracting), not after every reply.
        if extract_memory:
            await extract_and_save_memory(user_id, user_message, db)

        # Summarizer Check
        await check_and_summarize(conversation_id, db)

    except Exception:
        pass


async def fetch_ai_stream_and_persist(
    url: str,
    payload: dict,
    user_id: str,
    conversation_id: str | None,
    user_message: str,
    db_factory,
    queue: asyncio.Queue,
    extract_memory: bool = True,
):
    full_assistant_response = ""
    trailer = UsageTrailer()
    try:
        async with httpx.AsyncClient() as client:
            async with client.stream(
                "POST", url, json=payload, headers=focusly_ai_headers(), timeout=90.0
            ) as r:
                if r.status_code != 200:
                    error_text = await r.aread()
                    logger.error(
                        f"focusly-ai answered {r.status_code}: "
                        f"{error_text.decode('utf-8', errors='ignore')[:500]}"
                    )
                    await queue.put(("chunk", stream_error("unavailable")))
                    return

                async for chunk in r.aiter_text():
                    text = trailer.feed(chunk)
                    if text:
                        full_assistant_response += text
                        await queue.put(("chunk", text))
    except Exception:
        # The reason goes to the logs; the user gets a marker the front
        # turns into its own message: an unfinished reply, or no reply at all
        logger.exception("Error streaming from focusly-ai")
        code = "incomplete" if full_assistant_response else "unavailable"
        await queue.put(("error", stream_error(code)))
    finally:
        # Signal that the stream is complete
        await queue.put(("done", None))

        usage = trailer.usage
        if usage:
            logger.info(
                "AI usage user=%s model=%s input=%s cached=%s output=%s thoughts=%s",
                user_id,
                usage.get("model"),
                usage.get("input"),
                usage.get("cached"),
                usage.get("output"),
                usage.get("thoughts"),
            )
            # Toward the user's monthly cost cap
            try:
                async for cost_db in db_factory():
                    await add_ai_cost(cost_db, user_id, ai_cost_micros(usage))
                    break
            except Exception as e:
                logger.error(f"Could not record the AI cost: {e}")

        # Persist assistant reply to DB even if client disconnected mid-stream.
        # Error markers stay out of the history: a reply that was only an
        # error isn't saved at all.
        full_assistant_response = without_stream_errors(full_assistant_response)
        if conversation_id and full_assistant_response:
            try:
                async for new_db in db_factory():
                    await background_post_chat_tasks(
                        user_id,
                        conversation_id,
                        user_message,
                        strip_editor_blocks(full_assistant_response),
                        new_db,
                        token_usage=total_tokens(usage),
                        extract_memory=extract_memory,
                    )
                    break
            except Exception as e:
                logger.error(f"Error in background_post_chat_tasks: {e}")


async def stream_gemini_and_save(
    messages: list[dict[str, str]],
    system_context: AIContext,
    model: str,
    background_tasks: BackgroundTasks,
    user_id: str,
    conversation_id: str | None,
    user_message: str,
    db_factory,
    extract_memory: bool = True,
):
    url = f"{settings.FOCUSLY_AI_URL}/ai/chat"
    payload = {
        "messages": messages,
        "system_context": system_context.text,
        # Up to here the prompt repeats between messages: Claude caches it.
        "cache_prefix_chars": len(system_context.stable),
        "model": model,
        "include_usage": True,
    }

    queue: asyncio.Queue[tuple[str, str | None]] = asyncio.Queue()

    # Launch background task that runs to completion regardless of client disconnection
    asyncio.create_task(
        fetch_ai_stream_and_persist(
            url,
            payload,
            user_id,
            conversation_id,
            user_message,
            db_factory,
            queue,
            extract_memory,
        )
    )

    try:
        while True:
            msg_type, data = await queue.get()
            if msg_type == "done":
                break
            if msg_type == "error":
                if data:
                    yield data
                break
            if msg_type == "chunk":
                if data:
                    yield data
    except (asyncio.CancelledError, GeneratorExit):
        # Client disconnected or navigated away — the background task continues
        # running and will persist the assistant response and tasks to PostgreSQL.
        pass


from app.modules.insights.services.behavioral_analyzer import BehavioralAnalyzer


@router.post("/analyze-patterns")
async def analyze_patterns_endpoint(
    response: Response,
    current_user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    # One AI use, like a message (the Insights button asks for it)
    ai_use = await take_ai_use(db, current_user_id, await db.get(User, current_user_id))
    analyzer = BehavioralAnalyzer(db)
    signals = await analyzer.collect_signals(current_user_id)

    user_repo = UsersRepository(db)
    user_record = await user_repo.get_by_id(current_user_id)
    user_name = user_record.name if user_record and user_record.name else "ahí"

    url = f"{settings.FOCUSLY_AI_URL}/ai/analyze-patterns"
    payload = {
        "user_name": user_name,
        "hour_buckets": signals["hour_buckets"],
        "task_stats": signals["task_stats"],
        "session_stats": signals["session_stats"],
        "top_productive_hours": signals["top_productive_hours"],
        "work_style_hint": signals["work_style_hint"],
        "pending_tasks": signals.get("pending_tasks"),
    }

    async with httpx.AsyncClient() as client:
        try:
            r = await client.post(
                url, json=payload, headers=focusly_ai_headers(), timeout=30.0
            )
            if r.status_code != 200:
                raise UserError(
                    f"focusly-ai service returned code {r.status_code}",
                    code="ai_unavailable",
                    status=502,
                )
            result = r.json()
        except Exception:
            await give_back_ai_use(db, current_user_id, ai_use)
            logger.exception("Patterns analysis via focusly-ai failed")
            raise UserError(
                "Lumina no está disponible en este momento. Inténtalo de nuevo.",
                code="ai_unavailable",
                status=500,
            )
    response.headers.update(ai_use.headers())
    return result


@router.post("/chat")
async def chat_endpoint(
    body: ChatRequestSchema,
    background_tasks: BackgroundTasks,
    current_user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    if not body.messages:
        raise UserError(
            "Messages array cannot be empty", code="empty_message", status=400
        )

    # Plan limits, enforced here (the browser's own counter is only a hint):
    # the editor assistant is Pro only, and every message counts against the
    # plan's limit (see take_ai_use). 402 + a code tells the app to show the
    # Pro plans.
    user = await db.get(User, current_user_id)
    if not is_pro(user) and is_editor_request(
        document_context=body.document_context,
        persist=body.persist,
        workspace_id=body.workspaceId,
    ):
        raise HTTPException(
            status_code=402,
            detail={"code": "pro_required", "feature": "editor_ai"},
        )
    ai_use: AIUse = await take_ai_use(db, current_user_id, user)

    # We only care about the latest user message since we have state in DB
    latest_user_message = body.messages[-1].content

    # 1. Get or create conversation for user (none for one-shot utilities)
    conv_repo = ConversationRepository(db)
    conversation_id = body.conversationId
    conversation: Conversation | None = None
    if not body.persist:
        pass
    elif conversation_id:
        conversation = await conv_repo.get_by_id(conversation_id)
        if not conversation or conversation.userId != current_user_id:
            await give_back_ai_use(db, current_user_id, ai_use)
            raise HTTPException(status_code=404, detail="Conversation not found")
    else:
        if body.workspaceId:
            workspace = await WorkspacesRepository(db).get_by_id_and_user(
                body.workspaceId, current_user_id
            )
            if not workspace:
                await give_back_ai_use(db, current_user_id, ai_use)
                raise HTTPException(status_code=404, detail="Workspace not found")

        title = (body.conversationTitle or "").strip()[:80]
        if not title:
            clean_user_message = re.sub(
                r"(?:===|---)\s*ATTACHED FILE:.*",
                "",
                latest_user_message,
                flags=re.DOTALL,
            ).strip()
            if (
                not clean_user_message
                or clean_user_message
                == "Please review and analyze the following attached file(s):"
            ):
                file_match = re.search(
                    r"(?:===|---)\s*ATTACHED FILE:\s*([^\n\r]+?)\s*(?:===|---)",
                    latest_user_message,
                )
                clean_user_message = (
                    f"File: {file_match.group(1).strip()}"
                    if file_match
                    else "Document analysis"
                )
            title = clean_user_message[:30] + (
                "..." if len(clean_user_message) > 30 else ""
            )

        conversation = Conversation(
            id=str(uuid.uuid4()),
            userId=current_user_id,
            title=title,
            summary="",
            workspaceId=body.workspaceId,
        )
        await conv_repo.create(conversation)

    # 2. Save user message
    if conversation:
        user_msg = Message(
            id=str(uuid.uuid4()),
            conversationId=conversation.id,
            role="user",
            content=latest_user_message,
            tokenUsage=0,
        )
        msg_repo = MessageRepository(db)
        await msg_repo.create(user_msg)
        if conversation_id:
            # Continuing a thread moves it to the top of the history.
            await conv_repo.touch(conversation)
        await db.commit()

    # 3. What the model gets: one-shot rewrites need no user data, the
    # editor's assistant works on the document, the chat sees everything.
    one_shot = not body.persist and body.document_context is None
    editor = (
        body.document_context is not None
        or bool(body.workspaceId)
        or bool(getattr(conversation, "workspaceId", None))
    )

    # The conversation: the client sends just the new message and the thread
    # comes from the database, unless it sends a history of its own (e.g. a
    # retry, which drops the replies after the retried message). Either way,
    # older turns go shortened.
    history_source = [(m.role, m.content) for m in body.messages]
    if conversation and conversation_id and len(body.messages) == 1:
        stored = await MessageRepository(db).get_by_conversation_id(conversation.id)
        if stored:
            history_source = [(m.role, m.content) for m in stored]
            if history_source[-1] != ("user", latest_user_message):
                history_source.append(("user", latest_user_message))
    messages_payload = build_history(history_source) or [
        {"role": "user", "content": latest_user_message}
    ]

    # Pro past its monthly cost cap keeps going on the cheaper model
    selected_model = (
        LIGHT_MODEL
        if ai_use.economy
        else pick_model(
            body.model,
            latest_user_message,
            has_attachments=has_attachments(latest_user_message),
        )
    )
    user_turns = sum(1 for role, _ in history_source if role == "user")
    extract_memory = (
        bool(conversation)
        and not editor
        and worth_extracting(latest_user_message, user_turns)
    )

    # 4. Context Builder
    if one_shot:
        system_context = one_shot_context()
    else:
        system_context = await build_context(
            current_user_id,
            conversation.id if conversation else "",
            latest_user_message,
            db,
            client_time=body.clientTime,
            time_zone=body.timeZone,
            mode="editor" if editor else "full",
        )

    # Documents whose canvases' text Lumina also reads
    canvas_docs: list[str] = []

    # Apply selected context instructions
    if body.contextType in ("tasks", "calendar"):
        system_context.add(
            "\n\nCRITICAL CONTEXT MODE: The user has selected the 'Tasks / Calendar' context. "
            "Focus your answer primarily on analyzing, organizing, or answering questions about their tasks list and calendar events."
        )
    elif body.contextType == "roadmap":
        try:
            roadmap = await roadmap_block(
                db, current_user_id, body.timeZone, body.contextId or None
            )
        except Exception as e:
            logger.warning(f"Roadmap left out of the AI context: {e}")
            roadmap = ""
        system_context.add(
            "\n\nCRITICAL CONTEXT MODE: The user has selected the 'Roadmap' context: "
            "their tasks on a timeline of weeks (Tasks › Roadmap). Answer about it: "
            "what runs at the same time, what's overdue or at risk, which project is "
            "busiest, gaps. To move a task on it, propose UPDATE_TASK with "
            "\"start_date\" and/or \"deadline\".\n\n" + roadmap
        )
    elif body.contextType == "workspaces":
        system_context.add(
            "\n\nCRITICAL CONTEXT MODE: The user has selected the 'Workspaces' context. Focus your answer primarily on their workspaces, document notes, and organizing projects."
        )
    elif body.contextType in ("task", "event") and body.contextId:
        task_repo = TasksRepository(db)
        task_obj = await task_repo.get_by_id(body.contextId)
        if task_obj and task_obj.userId == current_user_id:
            system_context.add(
                f"\n\nCRITICAL CONTEXT MODE: The user has selected this specific Task as context:\n"
                f"- Title: {task_obj.title}\n"
                f"- Notes/Description: {task_obj.notes or 'No description'}\n"
                f"- Status: {task_obj.status}\n"
                f"- Priority: {task_obj.priorityLevel}\n"
                f"Please focus your response primarily on helping the user with this specific task."
            )
        else:
            try:
                items = await get_calendar_items(db, current_user_id)
                match_ev = next(
                    (it for it in items if it.get("id") == body.contextId), None
                )
                if match_ev:
                    summary = match_ev.get("summary") or "Sin título"
                    desc = match_ev.get("description") or "No description"
                    start_val = (match_ev.get("start") or {}).get("dateTime") or (
                        match_ev.get("start") or {}
                    ).get("date")
                    end_val = (match_ev.get("end") or {}).get("dateTime") or (
                        match_ev.get("end") or {}
                    ).get("date")
                    system_context.add(
                        f"\n\nCRITICAL CONTEXT MODE: The user has selected this specific Calendar Event as context:\n"
                        f"- Title: {summary}\n"
                        f"- Start: {start_val}\n"
                        f"- End: {end_val}\n"
                        f"- Notes/Description: {desc}\n"
                        f"Please focus your response primarily on helping the user with this calendar event."
                    )
            except Exception:
                pass
    elif body.contextType == "workspace" and body.contextId:
        workspace_repo = WorkspacesRepository(db)
        ws_obj = await workspace_repo.get_by_id_and_user(
            body.contextId, current_user_id
        )
        if ws_obj:
            # A workspace can be linked to a task via Workspace.taskId (set
            # when the user attaches this document to a task). This is a
            # direct FK, not just "shares the same folder" — without this
            # lookup the model has no way to know the link exists at all,
            # since neither ws_obj.title nor ws_obj.content mention it.
            linked_task_info = "None — this document is not linked to any task."
            if ws_obj.taskId:
                task_repo = TasksRepository(db)
                linked_task = await task_repo.get_by_id(ws_obj.taskId)
                if linked_task:
                    linked_task_info = (
                        f'"{linked_task.title}" (status: {linked_task.status}, '
                        f"priority: {linked_task.priorityLevel}, "
                        f"deadline: {to_user_time(linked_task.deadline, user_zone(body.timeZone)).isoformat() if linked_task.deadline else 'none'})"
                    )
            system_context.add(
                f"\n\nCRITICAL CONTEXT MODE: The user has selected this specific Workspace/Document as context:\n"
                f"- Title: {ws_obj.title}\n"
                f"- Content/Notes: {ws_obj.content or 'No content'}\n"
                f"- Task linked directly to this document: {linked_task_info}\n"
                f"Please focus your response primarily on discussing, explaining, or formatting the information in this specific workspace document."
            )
            canvas_docs.append(ws_obj.id)

    if body.document_context:
        system_context.add(
            "\n\nCRITICAL CONTEXT MODE: The user is currently looking at this exact "
            "document in the editor right now (this reflects their live, possibly "
            "unsaved edits — trust it over anything above with the same title):\n"
            f"{body.document_context}"
        )
        # The editor's document: named on the request when the conversation
        # starts, and kept on the conversation after that
        open_doc = body.workspaceId or getattr(conversation, "workspaceId", None)
        if open_doc:
            canvas_docs.append(open_doc)

    for doc_id in dict.fromkeys(canvas_docs):
        canvases = await document_canvases_text(db, doc_id, current_user_id)
        if canvases:
            system_context.add(canvases)

    task = body.task
    if task:
        system_context.add(
            f"\n\nThe user is currently viewing/focusing on this task:\n"
            f"- Title: {task.get('title', 'Untitled')}\n"
            f"- Notes/Description: {task.get('description') or 'No description provided'}\n"
            f"- Current Status: {task.get('status', 'N/A')}\n"
        )
        links = task.get("links", [])
        if links:
            system_context.add("\nAssociated Links:\n")
            for link in links:
                system_context.add(
                    f"- [{link.get('title', 'Link')}]({link.get('url', '#')})\n"
                )

    return StreamingResponse(
        stream_gemini_and_save(
            messages_payload,
            system_context,
            selected_model,
            background_tasks,
            current_user_id,
            conversation.id if conversation else None,
            latest_user_message,
            get_db,
            extract_memory=extract_memory,
        ),
        media_type="text/plain",
        headers={
            **({"X-Conversation-Id": conversation.id} if conversation else {}),
            **ai_use.headers(),
        }
        or None,
    )


def serialize_message(m: Message) -> dict[str, Any]:
    return {
        "id": m.id,
        "role": m.role,
        # Raw content may embed an internal `[ACTION: ...]` tool-call tag
        # (see action_parser.py) — never return that verbatim, it leaks
        # our internal action protocol and payload field names. Editor
        # blocks are stripped too: replies saved before they were removed on
        # write can still hold a whole document.
        "content": strip_editor_blocks(strip_action_tag(m.content)),
        "actions": extract_actions(m.content),
        "createdAt": m.createdAt.isoformat(),
    }


@router.get("/conversations")
async def get_conversations(
    current_user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    conv_repo = ConversationRepository(db)
    conversations = await conv_repo.get_all_by_user(current_user_id)
    return [
        {
            "id": c.id,
            "title": c.title,
            "summary": c.summary,
            "createdAt": c.createdAt.isoformat(),
            "updatedAt": c.updatedAt.isoformat(),
        }
        for c in conversations
    ]


@router.get("/conversations/{conversation_id}/messages")
async def get_conversation_messages(
    conversation_id: str,
    current_user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    # Verify ownership
    conv_repo = ConversationRepository(db)
    conversation = await conv_repo.get_by_id(conversation_id)
    if not conversation or conversation.userId != current_user_id:
        raise HTTPException(status_code=404, detail="Conversation not found")

    msg_repo = MessageRepository(db)
    messages = await msg_repo.get_by_conversation_id(conversation_id)
    return [serialize_message(m) for m in messages]


@router.get("/workspaces/{workspace_id}/conversations")
async def list_workspace_conversations(
    workspace_id: str,
    current_user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """The editor assistant's threads for a document, most recent first."""
    conversations = await ConversationRepository(db).list_for_workspace(
        current_user_id, workspace_id
    )
    openers = await MessageRepository(db).first_user_messages(
        [c.id for c in conversations]
    )
    return [
        {
            "id": c.id,
            "title": c.title,
            "preview": (
                editor_message_preview(openers[c.id].content) if c.id in openers else ""
            ),
            "createdAt": c.createdAt.isoformat(),
            "updatedAt": c.updatedAt.isoformat(),
        }
        for c in conversations
    ]


@router.get("/workspaces/{workspace_id}/conversation")
async def get_workspace_conversation(
    workspace_id: str,
    current_user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """The editor assistant's latest thread for a document, if any."""
    conversation = await ConversationRepository(db).get_latest_for_workspace(
        current_user_id, workspace_id
    )
    if not conversation:
        return {"conversationId": None, "messages": []}
    messages = await MessageRepository(db).get_by_conversation_id(conversation.id)
    return {
        "conversationId": conversation.id,
        "messages": [serialize_message(m) for m in messages],
    }


@router.delete("/conversations/{conversation_id}")
async def delete_conversation(
    conversation_id: str,
    current_user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    conv_repo = ConversationRepository(db)
    conversation = await conv_repo.get_by_id(conversation_id)
    if not conversation or conversation.userId != current_user_id:
        raise HTTPException(status_code=404, detail="Conversation not found")

    msg_repo = MessageRepository(db)
    try:
        await msg_repo.delete_by_conversation_id(conversation_id)
        await conv_repo.delete(conversation)
        await db.commit()
    except Exception:
        await db.rollback()
        logger.exception("Could not delete conversation %s", conversation_id)
        raise HTTPException(
            status_code=500, detail="No pudimos borrar la conversación."
        )
    return {"status": "success", "message": "Conversation deleted"}
