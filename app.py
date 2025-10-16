from flask import Flask, request
from slack_sdk import WebClient
import os
import logging
import re
import json
from datetime import datetime

# ---------------- Setup ----------------

# Logging configuration
logging.basicConfig(level=logging.INFO)

# Initialize Flask app
app = Flask(__name__)
slack_token = os.environ["SLACK_BOT_TOKEN"]
client = WebClient(token=slack_token)

# Environment Configuration
SOURCE_CHANNEL = os.environ["SOURCE_CHANNEL"]
HASHTAG_DEST_CHANNEL = os.environ["HASHTAG_DEST_CHANNEL"]
REACTION_DEST_CHANNEL = os.environ["REACTION_DEST_CHANNEL"]

# Hashtag config
HASHTAGS_RAW = os.environ.get("TARGET_HASHTAGS", "")
TARGET_HASHTAGS = set(tag.strip().lower() for tag in HASHTAGS_RAW.split(",") if tag.strip())

# Reaction approval thresholds
THRESHOLDS = {
    "thumbs_up_combo": {"+1": 2, "rocket": 1},              # :+1: + :rocket:
    "rocket_and_arm": {"rocket": 1, "mechanical_arm": 1},  # :rocket: + :mechanical_arm:
    "fire_only": {"fire": 1},                               # :fire:
}

# ---------------- Repost Tracking ----------------

REPOST_TRACK_FILE = "reposted.json"

def load_repost_history():
    if os.path.exists(REPOST_TRACK_FILE):
        with open(REPOST_TRACK_FILE, "r") as f:
            data = json.load(f)
            logging.info(f":open_file_folder: Loaded repost history: {len(data)} message(s) previously reposted.")
            return set(data)
    logging.info(":open_file_folder: No existing repost history found. Starting fresh.")
    return set()

def save_repost_history(history):
    with open(REPOST_TRACK_FILE, "w") as f:
        json.dump(list(history), f)
    logging.info(f":floppy_disk: Repost history saved. Total messages tracked: {len(history)}")

reposted_messages = load_repost_history()

# ---------------- Route ----------------

@app.route("/slack/events", methods=["POST"])
def slack_events():
    data = request.get_json(force=True, silent=True) or {}
    logging.debug(":inbox_tray: Raw event payload: %s", data)

    # Respond to Slack URL verification challenge
    if "challenge" in data:
        logging.info(":wrench: Responding to Slack challenge.")
        return data["challenge"]

    event = data.get("event", {})
    event_type = event.get("type")

    # ---------------- Reaction-Based Approval ----------------
    if event_type == "reaction_added":
        channel = event["item"]["channel"]
        ts = event["item"]["ts"]

        # skip if already reposted
        if ts in reposted_messages:
            logging.info(f":warning: Message {ts} already reposted. Skipping.")
            return "", 200

        # fetch original message and reactions
        try:
            res = client.reactions_get(channel=channel, timestamp=ts)
            message = res.get("message", {})
            reactions = message.get("reactions", [])
        except Exception as e:
            logging.error(f":x: Failed to fetch reactions: {e}")
            return "", 200

        # Count emoji reactions, including ok_hand
        counts = {"+1": 0, "rocket": 0, "mechanical_arm": 0, "fire": 0, "ok_hand": 0}
        for reaction in reactions:
            name = reaction.get("name")
            count = reaction.get("count", 0)
            if name.startswith("+1"):
                counts["+1"] += count
            elif name.startswith("rocket"):
                counts["rocket"] += count
            elif name == "mechanical_arm":
                counts["mechanical_arm"] = count
            elif name == "fire":
                counts["fire"] = count
            elif name == "ok_hand":
                counts["ok_hand"] = count

        logging.info(f":bar_chart: Reaction counts: {counts}")

        # helper to check thresholds
        def meets_threshold(th):
            return all(counts.get(emoji, 0) >= req for emoji, req in th.items())

        approved = (
            meets_threshold(THRESHOLDS["thumbs_up_combo"]) or
            meets_threshold(THRESHOLDS["rocket_and_arm"]) or
            meets_threshold(THRESHOLDS["fire_only"])
        )

        if approved:
            text = message.get("text", "")
            user = message.get("user", "unknown")
            logging.info(f":white_check_mark: Auto-approved message from <@{user}>")

            # build summary of reactions that triggered approval
            reaction_summary = [
                f":{emoji}: {cnt}"
                for emoji, cnt in counts.items()
                if emoji != "ok_hand" and cnt > 0
            ]
            summary_text = " ".join(reaction_summary)

            # if someone used :ok_hand:, fetch their full name for vetting
            vet_comment = ""
            ok_reaction = next((r for r in reactions if r.get("name") == "ok_hand"), None)
            if ok_reaction and ok_reaction.get("users"):
                lead_pm_id = ok_reaction["users"][-1]  # last user who did :ok_hand:
                try:
                    user_info = client.users_info(user=lead_pm_id).get("user", {}).get("profile", {})
                    lead_pm_name = user_info.get("real_name") or user_info.get("display_name") or lead_pm_id
                except Exception:
                    lead_pm_name = lead_pm_id
                date_str = datetime.now().strftime("%Y/%m/%d")
                vet_comment = f"Vetted on {date_str} by {lead_pm_name}\n"

            # post the approved message with vetting comment and reaction summary
            try:
                client.chat_postMessage(
                    channel=REACTION_DEST_CHANNEL,
                    text=(
                        f"{vet_comment}"
                        f":white_check_mark: Auto-approved from <@{user}> {summary_text}\n"
                        f"{text}"
                    ),
                    unfurl_links=False,
                    unfurl_media=False
                )
                reposted_messages.add(ts)
                save_repost_history(reposted_messages)
            except Exception as e:
                logging.error(f":x: Failed to post approved message: {e}")

    # ---------------- Hashtag-Based Forwarding ----------------
    elif event_type == "message" and "subtype" not in event:
        channel = event.get("channel")
        text = event.get("text", "")
        user = event.get("user", "")

        logging.info(f":speech_balloon: Message from <@{user}> in {channel}: {text}")

        if channel == SOURCE_CHANNEL:
            hashtags_in_message = {tag.lower() for tag in re.findall(r"#\w+", text)}
            matched_tags = TARGET_HASHTAGS.intersection(hashtags_in_message)

            logging.info(f":mag: Hashtags found: {hashtags_in_message}")
            logging.info(f":dart: Matched hashtags: {matched_tags}")

            if matched_tags:
                try:
                    client.chat_postMessage(
                        channel=HASHTAG_DEST_CHANNEL,
                        text=f":rocket: Auto-moved from <@{user}>:\n{text}",
                        unfurl_links=False,
                        unfurl_media=False
                    )
                    logging.info(":rocket: Message forwarded due to hashtag match.")
                except Exception as e:
                    logging.error(f":x: Failed to forward hashtag message: {e}")
            else:
                logging.info(":octagonal_sign: No matching hashtags found.")
        else:
            logging.info(f":package: Ignored message from channel {channel} (listening to {SOURCE_CHANNEL}).")

    else:
        logging.debug(f":information_source: Ignored event type: {event_type}")

    return "", 200

# ---------------- Run ----------------
if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 3000)))