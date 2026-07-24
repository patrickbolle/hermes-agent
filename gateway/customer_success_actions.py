from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from typing import Any, Dict, Tuple

logger = logging.getLogger(__name__)

HERMES_HOME = Path.home() / ".hermes"
SCRIPTS_DIR = HERMES_HOME / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import helpscout_safe_ops as hs  # type: ignore

QUEUE_PATH = HERMES_HOME / "data" / "review_ops" / "followup_draft_queue.json"
PATRICK_USER_ID = 367149
DRAFT_PENDING_TAG = "tempo-draft-pending"
SEND_APPROVED_TAG = "tempo-send-approved"
SLACK_REVIEWED_TAG = "tempo-slack-reviewed"


class CustomerSuccessActionError(RuntimeError):
    pass


def _now() -> str:
    return hs.iso_now()


def _load_json(path: Path) -> Dict[str, Any]:
    if not path.exists():
        raise CustomerSuccessActionError(f"Missing file: {path}")
    return json.loads(path.read_text())


def _save_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n")


def _load_queue() -> Dict[str, Any]:
    data = _load_json(QUEUE_PATH)
    data.setdefault("records", [])
    return data


def _find_record(data: Dict[str, Any], conversation_id: str) -> Tuple[Dict[str, Any], int]:
    wanted = str(conversation_id)
    for idx, record in enumerate(data.get("records", [])):
        if str(record.get("conversation_id")) == wanted:
            return record, idx
    raise CustomerSuccessActionError(f"No follow-up draft queue record for conversation {conversation_id}")


def _client() -> hs.HelpScoutClient:
    return hs.HelpScoutClient()


def _set_tags(client: hs.HelpScoutClient, conversation_id: str, tags: list[str]) -> dict[str, Any]:
    client.set_tags(conversation_id, tags)
    return hs.summarize_conversation(client.get_conversation(conversation_id))


def _add_note(client: hs.HelpScoutClient, conversation_id: str, note: str, status: str | None) -> None:
    client.add_note(conversation_id, note, status=status)


def _current_tags_and_status(client: hs.HelpScoutClient, conversation_id: str) -> tuple[list[str], str | None]:
    conv = hs.summarize_conversation(client.get_conversation(conversation_id))
    return hs.normalized_tags(conv.get("tags") or []), conv.get("status")


def _update_record(data: Dict[str, Any], idx: int, record: Dict[str, Any]) -> None:
    data["records"][idx] = record
    data["generated_at"] = _now()
    _save_json(QUEUE_PATH, data)


def approve_followup(conversation_id: str, actor: str = "Patrick via Slack") -> Dict[str, Any]:
    data = _load_queue()
    record, idx = _find_record(data, conversation_id)
    now = _now()
    current_status = (record.get("status") or "").lower()
    if current_status == "approved":
        return {
            "ok": True,
            "status": "approved",
            "conversation_id": str(conversation_id),
            "store_name": record.get("store_name"),
            "detail": "Already approved",
        }

    client = _client()
    tags, hs_status = _current_tags_and_status(client, conversation_id)
    final_tags = [t for t in tags if t.lower() != DRAFT_PENDING_TAG]
    final_tags = hs.normalized_tags(final_tags + [SEND_APPROVED_TAG, SLACK_REVIEWED_TAG])

    # Approval should only update the thread metadata. We intentionally do not
    # publish the draft as a customer-facing reply here because the review
    # workflow already has a separate send path and these replies were creating
    # noisy, late messages under Patrick's name.
    after = _set_tags(client, conversation_id, final_tags)
    note = (
        f"Tempo Slack action: {actor} approved the proactive follow-up draft. "
        "No customer-facing reply was sent from this action. "
        f"Marked local queue record approved at {now}."
    )
    _add_note(client, conversation_id, note, hs_status)

    record["status"] = "approved"
    record["approved_at"] = now
    record["approved_by"] = actor
    record["last_action_at"] = now
    record["last_action"] = "approve"
    _update_record(data, idx, record)
    return {
        "ok": True,
        "status": "approved",
        "sent": False,
        "send_error": None,
        "conversation_id": str(conversation_id),
        "store_name": record.get("store_name"),
        "detail": "Approved without sending a customer reply",
        "tags": after.get("tags") or final_tags,
    }


def skip_followup(conversation_id: str, actor: str = "Patrick via Slack") -> Dict[str, Any]:
    data = _load_queue()
    record, idx = _find_record(data, conversation_id)
    now = _now()
    current_status = (record.get("status") or "").lower()
    if current_status in {"skipped", "rejected"}:
        return {
            "ok": True,
            "status": current_status or "skipped",
            "conversation_id": str(conversation_id),
            "store_name": record.get("store_name"),
            "detail": "Already skipped",
        }

    client = _client()
    hs_error = None
    after_tags = None
    try:
        tags, hs_status = _current_tags_and_status(client, conversation_id)
        final_tags = [t for t in tags if t.lower() not in {DRAFT_PENDING_TAG, SEND_APPROVED_TAG}]
        final_tags = hs.normalized_tags(final_tags + [SLACK_REVIEWED_TAG])
        after = _set_tags(client, conversation_id, final_tags)
        after_tags = after.get("tags") or final_tags
        note = (
            f"Tempo Slack action: {actor} skipped the proactive follow-up draft at {now}. "
            "No customer-facing send was performed."
        )
        _add_note(client, conversation_id, note, hs_status)
    except Exception as exc:
        hs_error = str(exc)
        logger.warning(
            "[CS] HS writeback failed on skip for %s (conversation may be locked): %s",
            conversation_id, exc, exc_info=True,
        )

    record["status"] = "skipped"
    record["skipped_at"] = now
    record["skipped_by"] = actor
    record["last_action_at"] = now
    record["last_action"] = "skip"
    _update_record(data, idx, record)

    msg = "Draft skipped"
    if hs_error:
        msg += f" (Help Scout writeback failed: {hs_error})"
    else:
        msg += " and pending tags cleared"

    return {
        "ok": True,
        "status": "skipped",
        "conversation_id": str(conversation_id),
        "store_name": record.get("store_name"),
        "detail": msg,
        "tags": after_tags or [],
        "_hs_error": hs_error,
    }


def assign_takeover(conversation_id: str, actor: str = "Patrick via Slack") -> Dict[str, Any]:
    client = _client()
    before = hs.summarize_conversation(client.get_conversation(conversation_id))
    status = before.get("status")
    client.assign_conversation(conversation_id, PATRICK_USER_ID)
    tags = hs.normalized_tags((before.get("tags") or []) + [SLACK_REVIEWED_TAG])
    client.set_tags(conversation_id, tags)
    note = f"Tempo Slack action: {actor} marked this for Patrick takeover at {_now()}."
    client.add_note(conversation_id, note, status=status)
    after = hs.summarize_conversation(client.get_conversation(conversation_id))
    return {
        "ok": True,
        "status": "assigned",
        "conversation_id": str(conversation_id),
        "detail": "Assigned to Patrick",
        "assignee": after.get("assignee"),
        "tags": after.get("tags") or tags,
    }


def list_pending_followups(limit: int = 3) -> list[Dict[str, Any]]:
    data = _load_queue()
    records = [r for r in data.get("records", []) if (r.get("status") or "").lower() == "drafted"]
    records.sort(key=lambda r: (r.get("drafted_at") or r.get("created_at") or "", str(r.get("conversation_id") or "")), reverse=True)
    return records[:limit]


def mark_card_posted(conversation_id: str, channel_id: str, message_ts: str) -> Dict[str, Any]:
    data = _load_queue()
    record, idx = _find_record(data, conversation_id)
    now = _now()
    record["slack_card_posted_at"] = now
    record["slack_channel_id"] = channel_id
    record["slack_message_ts"] = message_ts
    _update_record(data, idx, record)
    return record
