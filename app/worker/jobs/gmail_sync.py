import logging
from typing import Dict, Any, List, Optional
from app.modules.connectors.google.auth import GoogleAuthManager, execute_google_request, GMAIL_SCOPES
from app.core.database import AsyncSessionLocal
from app.core.observability import extract_traceparent, safe_span_update, sanitize_error, stage_span, workflow_trace
from app.modules.connectors.google.models import GmailSyncState
from sqlalchemy import select

logger = logging.getLogger(__name__)

async def gmail_sync_job(
    ctx: Dict[Any, Any],
    kb_id: str,
    tenant_id: str,
    user_email: str,
    label_ids: List[str] = None,
    credentials: Dict[str, Any] = None,
    traceparent: Optional[str] = None,
):
    from app.core.config import get_settings
    if not getattr(get_settings(), "enable_gmail_connector", False):
        logger.info(f"Gmail connector disabled by feature flag (enable_gmail_connector=False). Skipping gmail_sync_job for {user_email}")
        return {"status": "disabled", "reason": "enable_gmail_connector is False"}

    logger.info(f"Starting gmail_sync_job for {user_email}")
    redis = ctx.get('redis')
    corr = extract_traceparent({"traceparent": traceparent}) if traceparent else None

    async with workflow_trace(
        name="arq_gmail_sync",
        module="gmail_connector",
        entry_point="worker.gmail_sync_job",
        tenant_id=str(tenant_id),
        user_id="system",
        session_id=f"kb-{kb_id}",
        correlation=corr,
        link_as_child=bool(corr and (corr.trace_id or corr.traceparent)),
        is_background_job=True,
        omit_content=True,
        tags=["worker", "arq", "connector", "gmail"],
        metadata={
            "kb_id": str(kb_id),
            "label_count": len(label_ids or []),
            "has_credentials": bool(credentials),
        },
    ) as obs:
        auth_manager = GoogleAuthManager()
        if credentials:
            auth_manager.load_credentials(credentials, scopes=GMAIL_SCOPES)

        async with auth_manager.get_client(user_email) as client:
            # 1. Determine if we have a history_id
            with stage_span("load_sync_state", metadata={"kb_id": str(kb_id)}) as st_sp:
                async with AsyncSessionLocal() as db:
                    query = select(GmailSyncState).where(GmailSyncState.user_id == user_email)
                    res = await db.execute(query)
                    sync_state = res.scalar_one_or_none()

                    # If label_ids are explicitly provided, force a full sync to ensure we capture
                    # the baseline for those specific labels (e.g. if the user switched from INBOX to STARRED).
                    history_id = sync_state.history_id if sync_state and not label_ids else None
                safe_span_update(
                    st_sp,
                    metadata={
                        "has_history_id": bool(history_id),
                        "sync_mode": "incremental" if history_id else "full",
                    },
                )

            message_ids = []
            new_history_id = None
            fell_back_to_full = False
            pages_fetched = 0

            with stage_span(
                "list_gmail_messages",
                metadata={"sync_mode": "incremental" if history_id else "full"},
            ) as list_sp:
                if history_id:
                    # Incremental sync using History API
                    logger.info(f"Performing incremental sync from historyId {history_id}")
                    params = {"startHistoryId": str(history_id)}
                    if label_ids:
                        params["labelId"] = label_ids[0] # History API only supports one labelId

                    page_token = None
                    has_more = True

                    while has_more:
                        if page_token:
                            params["pageToken"] = page_token

                        try:
                            res = await execute_google_request(client, "GET", f"/gmail/v1/users/{user_email}/history", params=params)
                            pages_fetched += 1
                            history_records = res.get("history", [])
                            for record in history_records:
                                if "messagesAdded" in record:
                                    for msg_added in record["messagesAdded"]:
                                        message_ids.append(msg_added["message"]["id"])

                            new_history_id = res.get("historyId")
                            page_token = res.get("nextPageToken")
                            if not page_token:
                                has_more = False
                        except Exception as e:
                            logger.error(f"Incremental sync failed: {e}")
                            # Fallback to full sync
                            fell_back_to_full = True
                            history_id = None
                            has_more = False
                            message_ids = []

                if not history_id:
                    # Full sync using Messages API
                    print(f"DEBUG: Performing full sync for {user_email} with label_ids={label_ids}")
                    page_token = None
                    has_more = True

                    while has_more:
                        params = {"maxResults": 500}
                        if label_ids:
                            # If multiple labels are selected, use 'q' parameter with OR logic
                            # because passing multiple labelIds to Gmail API acts as an AND operation
                            if len(label_ids) > 1:
                                params["q"] = " OR ".join([f"label:{label}" for label in label_ids])
                            else:
                                params["labelIds"] = label_ids
                        if page_token:
                            params["pageToken"] = page_token

                        print(f"DEBUG: Calling execute_google_request with params={params}")
                        res = await execute_google_request(client, "GET", f"/gmail/v1/users/{user_email}/messages", params=params)
                        pages_fetched += 1

                        messages = res.get("messages", [])
                        print(f"DEBUG: Google API returned {len(messages)} messages for this page.")
                        for msg in messages:
                            message_ids.append(msg["id"])

                        page_token = res.get("nextPageToken")
                        # For initial sync, get the current profile history ID to save it later
                        if not new_history_id:
                            profile_res = await execute_google_request(client, "GET", f"/gmail/v1/users/{user_email}/profile")
                            new_history_id = profile_res.get("historyId")

                        if not page_token:
                            has_more = False

                raw_message_count = len(message_ids)
                # Remove duplicates
                message_ids = list(set(message_ids))
                safe_span_update(
                    list_sp,
                    metadata={
                        "pages_fetched": pages_fetched,
                        "raw_message_count": raw_message_count,
                        "unique_message_count": len(message_ids),
                        "fell_back_to_full": fell_back_to_full,
                    },
                )
            logger.info(f"Found {len(message_ids)} messages to process")

            # Batch messages into groups of 100
            batch_size = 100
            batches_queued = 0
            with stage_span(
                "persist_sync_state_and_enqueue",
                metadata={"unique_message_count": len(message_ids), "batch_size": batch_size},
            ) as enq_sp:
                # Save new history state
                if new_history_id:
                    async with AsyncSessionLocal() as db:
                        if sync_state:
                            sync_state.history_id = int(new_history_id)
                        else:
                            sync_state = GmailSyncState(user_id=user_email, history_id=int(new_history_id))
                            db.add(sync_state)
                        await db.commit()

                tp_out = obs.get_traceparent()
                enqueue_kwargs = {"traceparent": tp_out} if tp_out else {}
                for i in range(0, len(message_ids), batch_size):
                    batch = message_ids[i:i + batch_size]
                    await redis.enqueue_job(
                        'email_processing_job',
                        kb_id,
                        tenant_id,
                        user_email,
                        batch,
                        i // batch_size,
                        credentials,
                        **enqueue_kwargs,
                    )
                    batches_queued += 1
                    logger.info(f"Enqueued email_processing_job batch {i // batch_size} with {len(batch)} messages")

                safe_span_update(
                    enq_sp,
                    metadata={
                        "history_state_updated": bool(new_history_id),
                        "batches_queued": batches_queued,
                    },
                )

        result = {"status": "success", "messages_queued": len(message_ids)}
        obs.set_output(result, metadata={"batches_queued": batches_queued})
        return result
