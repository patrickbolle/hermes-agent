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
import helpscout_reply_ops as reply_ops  # type: ignore

REVIEW_STATE_PATH = HERMES_HOME / "data" / "review_ops" / "review_outreach_state.json"
PATRICK_USER_ID = 367149
SLACK_REVIEWED_TAG = "tempo-slack-reviewed"


class ReviewActionError(RuntimeError):
    pass


def _now() -> str:
    return hs.iso_now()


def _load_json(path: Path) -> Dict[str, Any]:
    if not path.exists():
        raise ReviewActionError(f"Missing file: {path}")
    return json.loads(path.read_text())


def _save_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n")


def _load_state() -> Dict[str, Any]:
    data = _load_json(REVIEW_STATE_PATH)
    data.setdefault("records", [])
    return data


def _find_record(data: Dict[str, Any], canonical_key: str) -> Tuple[Dict[str, Any], int]:
    for idx, record in enumerate(data.get("records", [])):
        if str(record.get("canonical_key")) == canonical_key:
            return record, idx
    raise ReviewActionError(f"No review outreach record for key {canonical_key}")


def _client() -> reply_ops.HelpScoutClient:
    return reply_ops.HelpScoutClient()


def list_pending_review_requests(limit: int = 3) -> list[Dict[str, Any]]:
    """Return review-request candidates with status 'drafted' until Patrick approves or skips them."""
    data = _load_state()
    records = [
        r for r in data.get("records", [])
        if (r.get("status") or "").lower() == "drafted"
    ]
    records.sort(
        key=lambda r: (
            r.get("last_drafted_at") or r.get("last_seen_at") or "",
            str(r.get("canonical_key") or ""),
        ),
        reverse=True,
    )
    return records[:limit]


def mark_review_card_posted(canonical_key: str, channel_id: str, message_ts: str) -> Dict[str, Any]:
    data = _load_state()
    record, idx = _find_record(data, canonical_key)
    now = _now()
    record["slack_card_posted_at"] = now
    record["slack_channel_id"] = channel_id
    record["slack_message_ts"] = message_ts
    data["records"][idx] = record
    data["generated_at"] = now
    _save_json(REVIEW_STATE_PATH, data)
    return record


def approve_review(canonical_key: str, actor: str = "Patrick via Slack") -> Dict[str, Any]:
    """Approve and send a review request as a reply thread on the original conversation."""
    data = _load_state()
    record, idx = _find_record(data, canonical_key)

    current_status = (record.get("status") or "").lower()
    if current_status == "approved":
        return {
            "ok": True,
            "status": "approved",
            "canonical_key": canonical_key,
            "detail": "Already approved",
        }

    draft_text = str(record.get("review_draft") or record.get("draft_text") or "").strip()
    if not draft_text:
        # Fallback: try to read from the local draft file
        conversation_ids = record.get("conversation_ids") or []
        if conversation_ids:
            first_conv = str(conversation_ids[0])
            conv_num = str(record.get("conversation_number", ""))
            draft_dir = HERMES_HOME / "data" / "review_ops" / "followup_drafts"
            for pattern in [f"review-{conv_num}-{first_conv}.md", f"review-*-{first_conv}.md"]:
                if "*" in pattern:
                    from glob import glob
                    matches = sorted(glob(str(draft_dir / pattern)))
                    if matches:
                        draft_text = Path(matches[0]).read_text().strip()
                        break
                else:
                    fp = draft_dir / pattern
                    if fp.exists():
                        draft_text = fp.read_text().strip()
                        break
        if not draft_text:
            return {
                "ok": False,
                "status": "error",
                "canonical_key": canonical_key,
                "detail": "No draft text in record or local draft file",
            }

    # Find the original conversation to reply to
    conversation_ids = record.get("conversation_ids") or []
    if not conversation_ids:
        return {
            "ok": False,
            "status": "error",
            "canonical_key": canonical_key,
            "detail": "No conversation_ids in record",
        }

    conversation_id = str(conversation_ids[0])
    client = _client()

    # Publish the review request as a reply on the existing conversation
    sent = False
    send_error = None
    created_status = None
    try:
        result, conv = client.create_reply(
            conversation_id,
            text=draft_text,
            draft=False,
        )
        status_code, headers, resp_body = result
        sent = status_code in (200, 201)
        created_status = conv.get("status") if conv else None
    except Exception as exc:
        send_error = str(exc)
        logger.error("[Review] create_reply failed for %s: %s", conversation_id, exc, exc_info=True)

    # Tag and note on Help Scout
    try:
        store_name = record.get("store_name") or record.get("organization_domain") or "Unknown"
        client2 = hs.HelpScoutClient()
        conv2 = client2.get_conversation(conversation_id)
        tags = hs.normalized_tags(conv2.get("tags") or [])
        cur_status = conv2.get("status") or created_status
        final_tags = hs.normalized_tags(tags + [SLACK_REVIEWED_TAG])
        client2.set_tags(conversation_id, final_tags)
        note = (
            f"Tempo Slack action: {actor} approved the review request for {store_name}. "
            f"{'Sent as reply on this thread.' if sent else 'Send failed: ' + (send_error or 'unknown')} "
            f"Marked local state approved at {_now()}."
        )
        client2.add_note(conversation_id, note, status=cur_status)
    except Exception as exc:
        logger.warning("[Review] Tag/note writeback failed for %s: %s", conversation_id, exc)

    # Update local state
    now = _now()
    record["status"] = "approved"
    record["approved_at"] = now
    record["approved_by"] = actor
    record["request_sent_at"] = now
    data["records"][idx] = record
    data["generated_at"] = now
    _save_json(REVIEW_STATE_PATH, data)

    return {
        "ok": True,
        "status": "approved",
        "sent": sent,
        "send_error": send_error,
        "canonical_key": canonical_key,
        "store_name": record.get("store_name"),
        "conversation_id": conversation_id,
        "detail": "Review request sent as reply thread" if sent else f"Approved but send failed: {send_error}",
    }


def skip_review(canonical_key: str, actor: str = "Patrick via Slack") -> Dict[str, Any]:
    data = _load_state()
    record, idx = _find_record(data, canonical_key)

    now = _now()
    record["status"] = "skipped"
    record["skipped_at"] = now
    record["skipped_by"] = actor
    data["records"][idx] = record
    data["generated_at"] = now
    _save_json(REVIEW_STATE_PATH, data)

    return {
        "ok": True,
        "status": "skipped",
        "canonical_key": canonical_key,
        "store_name": record.get("store_name"),
        "detail": "Review request skipped",
    }
