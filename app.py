# app.py — Flask + Slack (instant-ACK + background worker + signature verification)
# -------------------------------------------------------------------------------
# Env needed:
#   SLACK_BOT_TOKEN, SLACK_SIGNING_SECRET, SOURCE_CHANNEL, HASHTAG_DEST_CHANNEL, REACTION_DEST_CHANNEL
# Optional:
#   TARGET_HASHTAGS (comma-separated like: "#news,#launch"), PORT
#
# Run: python app.py  (or via gunicorn -w 1 app:app)

import os
import re
import hmac
import json
import time
import hashlib
import logging
from datetime import datetime
from threading import Thread

from flask import Flask, request
from slack_sdk import WebClient

# ---------------- Setup ----------------

logging.basicConfig(level=logging.INFO)

app = Flask(__name__)
slack_token = os.environ["SLACK_BOT_TOKEN"]
client = WebClient(token=slack_token)

SOURCE_CHANNEL = os.environ["SOURCE_CHANNEL"]
HASHTAG_DEST_CHANNEL = os.environ["HASHTAG_DEST_CHANNEL"]
REACTION_DEST_CHANNEL = os.environ["REACTION_DEST_CHANNEL"]

HASHTAGS_RAW = os.environ.get("TARGET_HASHTAGS", "")
TARGET_HASHTAGS = set(tag.strip().lower() for tag in HASHTAGS_RAW.split(",") if tag.strip())

# Reaction approval thresholds (global)
THRESHOLDS = {
    "thumbs_up_combo": {"+1": 2, "rocket": 1},              # :+1: + :rocket:
    "rocket_and_arm": {"rocket": 1, "mechanical_arm": 1},   # :rocket: + :mechanical_arm:
    "fire_only": {"fire": 1},                               # :fire:
}

# ---------------- Repost / Forward Tracking ----------------

REPOST_TRACK_FILE = "reposted.json"      # ts of messages reposted by reactions
FORWARDED_TRACK_FILE = "forwarded.json"  # ts of messages forwarded by hashtags

def _load_set(path):
    if os.path.exists(path):
        try:
            with open(path, "r") as f:
                data = json.load(f)
            if isinstance(data, list):
                logging.info(f"Loaded {len(data)} items from {path}")
                return set(data)
        except Exception as e:
            logging.warning(f"Could not load {path}: {e}")
    return set()

def _save_set(path, s):
    try:
        with open(path, "w") as f:
            json.dump(list(s), f)
        logging.info(f"Saved {len(s)} items to {path}")
    except Exception as e:
        logging.error(f"Could not save {path}: {e}")

reposted_messages = _load_set(REPOST_TRACK_FILE)
forwarded_messages = _load_set(FORWARDED_TRACK_FILE)

# ---------------- Idempotency for Slack deliveries ----------------
# NOTE: In-memory; resets on restart. For stronger dedupe, use Redis/Upstash.
SEEN_EVENT_IDS = set()

# ---------------- Slack signature verification ----------------

def verify_slack_request(req) -> bool:
    """
    Verifies Slack's signing signature for this request.
    Returns True if valid (or if SLACK_SIGNING_SECRET is missing, we log a warning and allow),
    False if invalid.
    """
    signing_secret = os.environ.get("SLACK_SIGNING_SECRET")
    if not signing_secret:
        logging.warning("SLACK_SIGNING_SECRET not set — skipping signature verification (not recommended).")
        return True

    ts = req.headers.get("X-Slack-Request-Timestamp")
    sig = req.headers.get("X-Slack-Signature")

    if not ts or not sig:
        logging.warning("Missing Slack signature headers.")
        return False

    # Prevent replay attacks (5 minute window)
    try:
        if abs(time.time() - int(ts)) > 60 * 5:
            logging.warning("Stale Slack request timestamp.")
            return False
    except Exception:
        logging.warning("Invalid Slack timestamp format.")
        return False

    # Use raw body; cache=True lets us read it again later as JSON
    raw = req.get_data(cache=True, as_text=False) or b""
    basestring = b"v0:" + ts.encode("utf-8") + b":" + raw
    my_sig = "v0=" + hmac.new(
        signing_secret.encode("utf-8"),
        basestring,
        hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(my_sig, sig):
        logging.warning("Slack signature mismatch.")
        return False

    return True

# ---------------- Background worker ----------------

def process_event_async(data):
    """Do the real work after we've already ACKed Slack."""
    try:
        event = data.get("event", {}) or {}
        event_type = event.get("type")

        # ---------- Reaction-Based Approval ----------
        if event_type == "reaction_added":
            item = event.get("item") or {}
            channel = item.get("channel")
            ts = item.get("ts")
            if not channel or not ts:
                return

            # skip if already reposted
            if ts in reposted_messages:
                logging.info(f":warning: Message {ts} already reposted. Skipping.")
                return

            # fetch original message + reactions
            try:
                res = client.reactions_get(channel=channel, timestamp=ts)
                message = res.get("message", {}) or {}
                reactions = message.get("reactions", []) or []
            except Exception as e:
                logging.error(f":x: Failed to fetch reactions: {e}")
                return

            # count relevant reactions (including ok_hand for vetting)
            counts = {"+1": 0, "rocket": 0, "mechanical_arm": 0, "fire": 0, "ok_hand": 0}
            for r in reactions:
                name = r.get("name")
                cnt = r.get("count", 0) or 0
                if name.startswith("+1"):
                    counts["+1"] += cnt
                elif name.startswith("rocket"):
                    counts["rocket"] += cnt
                elif name == "mechanical_arm":
                    counts["mechanical_arm"] = cnt
                elif name == "fire":
                    counts["fire"] = cnt
                elif name == "ok_hand":
                    counts["ok_hand"] = cnt
            logging.info(f":bar_chart: Reaction counts: {counts}")

            def meets_threshold(th):
                return all(counts.get(emoji, 0) >= req for emoji, req in th.items())

            approved = (
                meets_threshold(THRESHOLDS["thumbs_up_combo"]) or
                meets_threshold(THRESHOLDS["rocket_and_arm"]) or
                meets_threshold(THRESHOLDS["fire_only"])
            )
            if not approved:
                return

            text = message.get("text", "") or ""
            user = message.get("user", "unknown")

            # build summary of reactions that triggered approval
            reaction_summary = [
                f":{emoji}: {cnt}"
                for emoji, cnt in counts.items()
                if emoji != "ok_hand" and cnt > 0
            ]
            summary_text = " ".join(reaction_summary)

            # vetting comment if :ok_hand: present
            vet_comment = ""
            ok_reaction = next((r for r in reactions if r.get("name") == "ok_hand"), None)
            if ok_reaction and ok_reaction.get("users"):
                lead_pm_id = ok_reaction["users"][-1]  # last user who reacted
                try:
                    profile = client.users_info(user=lead_pm_id).get("user", {}).get("profile", {}) or {}
                    lead_pm_name = profile.get("real_name") or profile.get("display_name") or lead_pm_id
                except Exception:
                    lead_pm_name = lead_pm_id
                date_str = datetime.now().strftime("%Y/%m/%d")
                vet_comment = f"Vetted on {date_str} by {lead_pm_name}\n"

            # post approved message
            try:
                client.chat_postMessage(
                    channel=REACTION_DEST_CHANNEL,
                    text=(
                        f"{vet_comment}"
                        f":white_check_mark: Auto-approved from <@{user}> {summary_text}\n"
                        f"{text}"
                    ),
                    unfurl_links=False,
                    unfurl_media=False,
                )
                reposted_messages.add(ts)
                _save_set(REPOST_TRACK_FILE, reposted_messages)
                logging.info(f":white_check_mark: Reposted message {ts} to {REACTION_DEST_CHANNEL}")
            except Exception as e:
                logging.error(f":x: Failed to post approved message: {e}")

        # ---------- Hashtag-Based Forwarding ----------
        elif event_type == "message" and "subtype" not in event:
            channel = event.get("channel")
            text = event.get("text", "") or ""
            user = event.get("user", "") or ""
            ts = event.get("ts")  # used for dedupe

            logging.info(f":speech_balloon: Message from <@{user}> in {channel}: {text}")

            # only forward from the configured source channel
            if channel != SOURCE_CHANNEL:
                logging.info(f":package: Ignored message from channel {channel} (listening to {SOURCE_CHANNEL}).")
                return

            # dedupe: if we already forwarded this ts, skip
            if ts and ts in forwarded_messages:
                logging.info(f":warning: Message {ts} already forwarded. Skipping.")
                return

            hashtags_in_message = {tag.lower() for tag in re.findall(r"#\w+", text)}
            matched_tags = TARGET_HASHTAGS.intersection(hashtags_in_message)

            logging.info(f":mag: Hashtags found: {hashtags_in_message}")
            logging.info(f":dart: Matched hashtags: {matched_tags}")

            if not matched_tags:
                logging.info(":octagonal_sign: No matching hashtags found.")
                return

            try:
                client.chat_postMessage(
                    channel=HASHTAG_DEST_CHANNEL,
                    text=f":rocket: Auto-moved from <@{user}>:\n{text}",
                    unfurl_links=False,
                    unfurl_media=False,
                )
                if ts:
                    forwarded_messages.add(ts)
                    _save_set(FORWARDED_TRACK_FILE, forwarded_messages)
                logging.info(":rocket: Message forwarded due to hashtag match.")
            except Exception as e:
                logging.error(f":x: Failed to forward hashtag message: {e}")

        else:
            logging.debug(f":information_source: Ignored event type: {event_type}")

    except Exception as e:
        logging.exception(f"Background processing failed: {e}")

# ---------------- Routes ----------------

@app.route("/healthz", methods=["GET"])
def healthz():
    return {"ok": True}, 200

@app.route("/slack/events", methods=["POST"])
def slack_events():
    # 1) Verify Slack signature BEFORE reading JSON/doing anything
    if not verify_slack_request(request):
        return "invalid signature", 403

    # 2) Now it's safe to parse the JSON
    data = request.get_json(force=True, silent=True) or {}

    # Slack URL verification challenge
    if "challenge" in data:
        logging.info(":wrench: Responding to Slack challenge.")
        return data["challenge"], 200

    # Idempotency using Slack's event_id (prevents duplicate processing on retries)
    ev_id = data.get("event_id")
    if ev_id and ev_id in SEEN_EVENT_IDS:
        # Optional hint to Slack to stop retrying
        resp = app.response_class(response="", status=200)
        resp.headers["X-Slack-No-Retry"] = "1"
        return resp
    if ev_id:
        SEEN_EVENT_IDS.add(ev_id)

    # ACK immediately; do the real work in background to avoid Slack timeouts
    Thread(target=process_event_async, args=(data,), daemon=True).start()
    return "", 200

# ---------------- Run ----------------

if __name__ == "__main__":
    # For simplicity on Render Free, prefer a single worker (no multiprocess).
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 3000)))
