#!/usr/bin/env python3
"""score-bot.py

Slack Puzzle Tracker — main entry point.

Wires up the Slack app, creates the SheetStore and WebClient globals,
registers slash commands, and handles incoming messages (score parsing
and natural-language queries).

All business logic lives in dedicated modules:
  - config.py          — environment, logging, constants
  - game_registry.py   — dynamic game registry + compiled regexes
  - parser.py          — score parsing (ParsedScore, parse_score)
  - day_utils.py       — day-key arithmetic, puzzle filtering
  - sheet_store.py     — Google Sheets data layer (SheetStore)
  - scoring.py         — winner computation, summary formatting
  - finalization.py    — finalize_day / finalize_due_days
  - monthly_summary.py — month-end standings, records, and commentary
  - insights.py        — daily recap generation + AI rewriting
  - nl_query.py        — natural-language query translation + execution
"""

import sys
import types
import time
import logging
from pathlib import Path
from datetime import datetime

from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler
from slack_sdk.web import WebClient

# ---------------------------------------------------------------------------
# Import all modules (re-export for backward compatibility with
# reconcile_day.py, scan_slack_day.py, and slash-command modules that
# dynamically load score-bot.py and access attributes on the module).
# ---------------------------------------------------------------------------
from config import (
    TZ, SCORE_DAY_TZ, DAY_FMT,
    SLACK_BOT_TOKEN, SLACK_APP_TOKEN, SCORE_CHANNEL_ID, ADMIN_USER_IDS,
    SPREADSHEET_ID, GOOGLE_SA_FILE,
    PLAYERS_EXPECTED, TROPHY, NECKTIE,
    POST_DAILY_RECAP, DAILY_RECAP_IN_THREAD,
    NL_QUERY_ENABLED, NL_QUERY_IN_THREAD,
    validate_runtime_config,
)

try:
    validate_runtime_config()
except ValueError as exc:
    raise SystemExit(str(exc)) from None

from diagnostics import log_runtime_info

from game_registry import game_registry, _DEFAULT_GAMES, GameRegistryCache
from parser import (
    ParsedScore, parse_score, parse_score_for_day, normalize_game, canonical_user_id,
    strip_mrkdwn_wrap,
)
from day_utils import (
    day_key_from_ts, day_end_utc_from_day_key, is_day_closed,
    prev_day_key, next_day_key, month_range_for_day_key,
    month_key_for_day, month_bounds, prev_month_key, is_month_closed,
    choose_primary_puzzle_ids, filter_records_to_primary_puzzles,
    expected_players_for_day, count_complete_players,
    primary_puzzle_id_for_day_game, bump_day_if_future_puzzle, resolve_score_day,
    move_future_puzzle_scores, resolve_pinpoint_fail_score,
)
from sheet_store import SheetStore
from scoring import compute_daily_winners, format_summary, compact_awards
from finalization import finalize_day as _finalize_day_impl, finalize_due_days as _finalize_due_days_impl
from monthly_summary import (
    finalize_month as _finalize_month_impl,
    finalize_due_months as _finalize_due_months_impl,
    build_monthly_facts, load_month_facts, render_monthly_standings_text,
)
from gsheets_safe import utc_now_iso, spool_jsonl, response_status_code
from insights import build_daily_facts, build_daily_recap_text, build_monthly_recap_text
from nl_query import (
    answer_nl_query, follow_up_question, is_nl_query_text, slack_messages, strip_nl_query_prefix,
)

from recap_commands import register_recap_commands
from update_commands import register_update_commands


# ---------------------------------------------------------------------------
# NL-query routing
# ---------------------------------------------------------------------------
def _looks_like_nl_query(text: str) -> bool:
    """Treat a message addressed to the bot (`bot,`, `hey bot,`) or a leading `?` as a history query."""
    return is_nl_query_text((text or "").strip())


# Questions the bot answered with a question of its own, by thread. A reply there that adds
# the missing detail completes the question, prefix or not. Lost on restart, which only means
# asking again.
_open_questions: dict[str, str] = {}


def _question_for_bot(text: str, thread_ts: str, today) -> str:
    """The question a message puts to the bot, or "" when it isn't talking to it."""
    open_question = _open_questions.get(thread_ts)
    if open_question:
        completed = follow_up_question(open_question, text, game_registry.game_names(), today=today)
        if completed:
            return completed
    return text if _looks_like_nl_query(text) else ""


def _note_open_question(thread_ts: str, question: str, answer: str) -> None:
    _open_questions.pop(thread_ts, None)
    # A one-line question. A recap can end in a rhetorical one, which nobody has to answer.
    if answer.rstrip().endswith("?") and "\n" not in answer:
        _open_questions[thread_ts] = strip_nl_query_prefix(question)
        for old in list(_open_questions)[:-50]:
            _open_questions.pop(old, None)


# ---------------------------------------------------------------------------
# Thin wrappers that bind the module-level store/client globals
# (so slash commands and utility scripts can call finalize_day(day, channel)
# with the same signature as the original monolith).
# ---------------------------------------------------------------------------
def finalize_day(
    day,
    channel,
    post=True,
    force=False,
    now_utc=None,
    *,
    post_scores=True,
    post_recap=None,
):
    return _finalize_day_impl(
        day,
        channel,
        store,
        client,
        post=post,
        force=force,
        now_utc=now_utc,
        post_scores=post_scores,
        post_recap=post_recap,
    )


def finalize_due_days(channel, post=True):
    return _finalize_due_days_impl(channel, store, client, post=post)


def finalize_month(month, channel, post=True, force=False, now_utc=None):
    return _finalize_month_impl(month, channel, store, client, post=post, force=force, now_utc=now_utc)


def finalize_due_months(channel, post=True, now_utc=None):
    return _finalize_due_months_impl(channel, store, client, post=post, now_utc=now_utc)


# ---------------------------------------------------------------------------
# Slack app + globals
# ---------------------------------------------------------------------------
log_runtime_info(logging.getLogger("score-bot"), Path(__file__).resolve().parent)
app = App(token=SLACK_BOT_TOKEN)
client = WebClient(token=SLACK_BOT_TOKEN)
store = SheetStore(SPREADSHEET_ID, GOOGLE_SA_FILE)

_NL_USER_NAME_CACHE = {}
_NL_USER_NAME_CACHE_FETCHED_AT = 0.0


def _normalize_nl_user_name(value):
    return " ".join(str(value or "").strip().casefold().split())


def _resolve_nl_user_name(name):
    """Resolve an exact Slack display name/real name, caching the directory for an hour."""
    global _NL_USER_NAME_CACHE, _NL_USER_NAME_CACHE_FETCHED_AT
    normalized = _normalize_nl_user_name(name)
    if not normalized:
        return ""
    if time.time() - _NL_USER_NAME_CACHE_FETCHED_AT > 3600:
        directory = {}
        cursor = None
        try:
            while True:
                response = client.users_list(limit=200, cursor=cursor) if cursor else client.users_list(limit=200)
                for member in response.get("members", []) or []:
                    if member.get("deleted") or member.get("is_bot"):
                        continue
                    profile = member.get("profile") or {}
                    uid = str(member.get("id") or "").strip()
                    if not uid:
                        continue
                    for alias in (profile.get("display_name"), profile.get("real_name"), member.get("real_name"), member.get("name")):
                        key = _normalize_nl_user_name(alias)
                        if key:
                            directory.setdefault(key, set()).add(uid)
                cursor = str((response.get("response_metadata") or {}).get("next_cursor") or "").strip()
                if not cursor:
                    break
            _NL_USER_NAME_CACHE = directory
        except Exception:
            # If Slack has no users:read scope or is temporarily unavailable,
            # preserve any prior cache and let the query invite an @mention.
            pass
        finally:
            _NL_USER_NAME_CACHE_FETCHED_AT = time.time()
    matches = _NL_USER_NAME_CACHE.get(normalized) or set()
    return next(iter(matches)) if len(matches) == 1 else ""

# Register slash commands (pass this module so they can access store, etc.)
_this_mod = sys.modules.get(__name__)
if _this_mod is None:
    _this_mod = types.SimpleNamespace(**globals())

register_recap_commands(app, _this_mod)
register_update_commands(app, _this_mod)

# Load the dynamic game registry from the GameRegistry sheet.
game_registry.rebuild(store)


# ---------------------------------------------------------------------------
# Message handler
# ---------------------------------------------------------------------------
def _parsed_score_for_spool(parsed):
    if parsed is None:
        return None
    return {
        "game": getattr(parsed, "game", None),
        "puzzle_id": getattr(parsed, "puzzle_id", None),
        "metric_type": getattr(parsed, "metric_type", None),
        "metric_value": getattr(parsed, "metric_value", None),
        "display": getattr(parsed, "display", None),
        "tiebreak_value": getattr(parsed, "tiebreak_value", None),
        "status": getattr(parsed, "status", ""),
        "score_day": getattr(parsed, "score_day", None),
    }


def _redact_payload_secrets(value):
    secret_keys = {"token", "authorization", "access_token", "bot_token", "bot_access_token", "user_token"}
    if isinstance(value, dict):
        return {
            key: _redact_payload_secrets(item)
            for key, item in value.items()
            if str(key).casefold() not in secret_keys
        }
    if isinstance(value, list):
        return [_redact_payload_secrets(item) for item in value]
    return value


def _spool_ingestion_failure(
    body, event_id, message_day, resolved_day, user_id, slack_ts, parsed,
    text, failed_stage, exc, logger,
):
    logger.error(
        "Score ingestion failed stage=%s message_day=%s user=%s event_id=%s error_type=%s",
        failed_stage,
        message_day,
        user_id,
        event_id,
        type(exc).__name__,
    )
    record = {
        "message_day": message_day,
        "resolved_day": resolved_day,
        "day": resolved_day,
        "event_id": event_id,
        "payload": _redact_payload_secrets(body),
        "raw_text": text,
        "user_id": user_id,
        "slack_ts": slack_ts,
        "parsed": _parsed_score_for_spool(parsed),
        "failed_stage": failed_stage,
        "error_type": type(exc).__name__,
        "http_status": response_status_code(exc),
        "logged_at": utc_now_iso(),
    }
    try:
        spool_jsonl(str(Path(__file__).resolve().parent / "scores_spool.jsonl"), record)
    except Exception as spool_exc:
        logger.error(
            "Failed to spool score ingestion event_id=%s error_type=%s",
            event_id,
            type(spool_exc).__name__,
        )


@app.event("message")
def handle_message(body, event, logger):
    # Keep the shared Events ledger limited to human messages from the single
    # configured score channel. An empty configuration fails closed here.
    subtype = event.get("subtype")
    channel = event.get("channel", "")
    if not SCORE_CHANNEL_ID or channel != SCORE_CHANNEL_ID:
        return
    if subtype not in (None, "message_changed", "thread_broadcast"):
        return

    # Treat edits as fresh posts: promote event["message"] to top-level
    # so a corrected score replaces the prior value via upsert_score.
    if subtype == "message_changed":
        inner = event.get("message") or {}
        if (
            not isinstance(inner, dict)
            or inner.get("subtype") not in (None, "thread_broadcast")
            or inner.get("bot_id")
            or inner.get("bot_profile")
        ):
            return
        text = (inner.get("text") or "").strip()
        user_id = canonical_user_id(inner.get("user") or "")
        slack_ts = (inner.get("ts") or "").strip()
    elif event.get("bot_id") or event.get("bot_profile"):
        return
    else:
        # "thread_broadcast" is an ordinary human post made as a thread reply
        # with "Also send to #channel" checked, so keep it in channel history.
        text = (event.get("text") or "").strip()
        user_id = canonical_user_id(event.get("user") or "")
        slack_ts = (event.get("ts") or "").strip()

    if not text or not user_id or not slack_ts:
        return

    # Dedup + persist only supported, human, in-channel events. Keep ordinary
    # score-channel text so later registry changes can re-parse missed scores.
    event_id = body.get("event_id", "")
    if event_id:
        if not store.claim_event(event_id):
            return
        store.log_event(event_id, body)

    message_day = None
    parsed = None
    resolved_day = None
    failed_stage = "message_day"

    try:
        message_day = day_key_from_ts(slack_ts)
        failed_stage = "score_parse"
        parsed = parse_score_for_day(text, message_day)

        # Resolve Pinpoint concessions using the day's stored puzzle id.
        if not parsed:
            failed_stage = "pinpoint_lookup"
            parsed = resolve_pinpoint_fail_score(text, message_day, store_obj=store)
    except Exception as exc:
        _spool_ingestion_failure(
            body, event_id, message_day, resolved_day, user_id, slack_ts, parsed,
            text, failed_stage, exc, logger,
        )
        return

    if not parsed:
        # Natural-language history queries have to be addressed to the bot, or answer a
        # question it asked in the same thread.
        # Don't trigger NL-query replies for edits — only for fresh posts.
        if subtype != "message_changed" and NL_QUERY_ENABLED:
            # A Slack thread hangs off its first message, never off a reply in it.
            thread_ts = event.get("thread_ts") or slack_ts
            try:
                today = datetime.now(TZ).date()
                question = _question_for_bot(text, thread_ts, today)
                if not question:
                    return
                answer = answer_nl_query(
                    question,
                    asker_user_id=user_id,
                    store=store,
                    games=game_registry.game_names(),
                    normalize_game=normalize_game,
                    today=today,
                    slack_ts=slack_ts,
                    resolve_user_name=_resolve_nl_user_name,
                )
                for message in slack_messages(answer):
                    kwargs = {"channel": channel, "text": message}
                    if NL_QUERY_IN_THREAD:
                        kwargs["thread_ts"] = thread_ts
                    client.chat_postMessage(**kwargs)
                _note_open_question(thread_ts, question, answer)
            except Exception as e:
                logger.exception(f"NL query failed: {e}")
        return

    try:
        failed_stage = "day_resolution"
        resolved_day = resolve_score_day(message_day, parsed, store_obj=store)
        failed_stage = "score_upsert"
        store.upsert_score(resolved_day, user_id, parsed, slack_ts, text)
    except Exception as exc:
        _spool_ingestion_failure(
            body, event_id, message_day, resolved_day, user_id, slack_ts, parsed,
            text, failed_stage, exc, logger,
        )
        return

    # Single finalization path
    try:
        finalize_due_days(channel, post=True)
    except Exception as e:
        logger.exception(f"finalize_day failed: {e}")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def main():
    SocketModeHandler(app, SLACK_APP_TOKEN).start()


if __name__ == "__main__":
    main()
