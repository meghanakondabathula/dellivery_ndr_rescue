import json
import os
import re
import threading
import time
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path

import requests
from flask import Flask, jsonify, render_template, request
from flask_sqlalchemy import SQLAlchemy


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

BASE = Path(__file__).resolve().parent

app = Flask(__name__)
app.config["SECRET_KEY"] = os.getenv("SECRET_KEY", "change-me")
app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///" + str(BASE / "dellivery.db")
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

db = SQLAlchemy(app)

TMS_URL = os.getenv(
    "TMS_BASE_URL",
    "https://d2fx6o52qv8n2b.cloudfront.net"
).rstrip("/")
TMS_KEY = os.getenv("TMS_API_KEY", "").strip()

# Demo data is loaded only when LOCAL_DEMO=true is explicitly set.
# Default false prevents the supplied local dataset from being loaded
# automatically when testing the live TMS sandbox.
DEMO = os.getenv("LOCAL_DEMO", "false").lower() == "true"
EVAL = os.getenv("ENABLE_EVAL_HOOKS", "true").lower() == "true"


# ---------------------------------------------------------------------------
# Database models
# ---------------------------------------------------------------------------

class Shipment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    awb = db.Column(db.String(80), unique=True)
    ndr_id = db.Column(db.String(80))
    brand = db.Column(db.String(80))
    reason = db.Column(db.String(80))
    name = db.Column(db.String(100))
    phone = db.Column(db.String(30))
    language = db.Column(db.String(20))
    city = db.Column(db.String(80))
    pincode = db.Column(db.String(10))
    status = db.Column(db.String(30), default="open")


class Conversation(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    cid = db.Column(db.String(80), unique=True)
    awb = db.Column(db.String(80))
    language = db.Column(db.String(20))
    reason = db.Column(db.String(80))
    state = db.Column(db.String(30), default="start")
    status = db.Column(db.String(30), default="active")
    outcome = db.Column(db.String(40), default="pending")
    reminder = db.Column(db.Boolean, default=False)
    opted_out = db.Column(db.Boolean, default=False)
    takeover = db.Column(db.Boolean, default=False)
    context = db.Column(db.Text, default="{}")
    created = db.Column(db.DateTime, default=datetime.utcnow)


class Message(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    cid = db.Column(db.String(80))
    sender = db.Column(db.String(20))
    text = db.Column(db.Text)
    created = db.Column(db.DateTime, default=datetime.utcnow)


class Timeline(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    awb = db.Column(db.String(80))
    event = db.Column(db.String(80))
    detail = db.Column(db.String(300))
    created = db.Column(db.DateTime, default=datetime.utcnow)


# ---------------------------------------------------------------------------
# General helpers
# ---------------------------------------------------------------------------

def timeline(awb, event, detail=""):
    db.session.add(
        Timeline(awb=awb, event=event, detail=str(detail)[:300])
    )
    db.session.commit()


def mask(phone):
    """Keep only the last four digits of a phone number."""
    if not phone:
        return ""
    value = str(phone)
    return ("*" * max(0, len(value) - 4)) + value[-4:]


def event_parts(event):
    """
    Extract shipment/customer/address fields from an NDR event.
    The sandbox response uses a top-level data array.
    """
    shipment = event.get("shipment") or {}
    customer = event.get("customer") or shipment.get("customer") or {}
    address = event.get("address") or shipment.get("address") or {}

    awb = event.get("awb") or shipment.get("awb")
    reason = (
        event.get("reason_code")
        or event.get("reason")
        or shipment.get("reason_code")
    )

    return {
        "awb": awb,
        "ndr_id": event.get("ndr_id") or event.get("id"),
        "brand": event.get("brand") or shipment.get("brand"),
        "reason": reason,
        "name": customer.get("name"),
        "phone": mask(customer.get("phone")),
        "language": (
            customer.get("preferred_language")
            or event.get("preferred_language")
            or "en"
        ),
        "city": address.get("city"),
        "pincode": address.get("pincode"),
    }


# ---------------------------------------------------------------------------
# TMS API client
# ---------------------------------------------------------------------------

# TMS limit: 30 requests/minute per API key.
# This lock spaces requests from this local application.
tms_lock = threading.Lock()
last_tms_call = [0.0]
EVAL_KEYS = {}


class TMS:
    def __init__(self, key=None):
        self.key = (key or TMS_KEY or "").strip()

    def call(self, method, path, data=None, idem=None):
        if not self.key:
            raise RuntimeError(
                "TMS_API_KEY is not set. Set it in the same terminal "
                "where you start Flask."
            )

        headers = {
            "Authorization": "Bearer " + self.key,
            "Content-Type": "application/json",
        }
        if idem:
            headers["Idempotency-Key"] = idem

        last_error = None

        for attempt in range(4):
            # Keep requests below the sandbox's 30 requests/minute limit.
            with tms_lock:
                delay = max(
                    0,
                    2.05 - (time.monotonic() - last_tms_call[0])
                )
                if delay:
                    time.sleep(delay)
                last_tms_call[0] = time.monotonic()

            try:
                response = requests.request(
                    method=method,
                    url=TMS_URL + path,
                    json=data,
                    headers=headers,
                    timeout=30,
                )

                if response.status_code == 429:
                    retry_after = response.headers.get("Retry-After", "3")
                    try:
                        wait_seconds = min(max(int(retry_after), 1), 15)
                    except ValueError:
                        wait_seconds = 3
                    last_error = RuntimeError(
                        "TMS rate limit reached (429). Retrying."
                    )
                    time.sleep(wait_seconds)
                    continue

                if response.status_code >= 500:
                    last_error = RuntimeError(
                        "TMS server error: HTTP " + str(response.status_code)
                    )
                    time.sleep(0.5 * (2 ** attempt))
                    continue

                response.raise_for_status()

                if not response.content:
                    return {}

                try:
                    return response.json()
                except ValueError as exc:
                    raise RuntimeError(
                        "TMS returned a response that was not valid JSON."
                    ) from exc

            except requests.RequestException as exc:
                last_error = exc
                if attempt == 3:
                    raise RuntimeError(
                        "Could not connect to TMS: " + str(exc)
                    ) from exc
                time.sleep(0.5 * (2 ** attempt))

        raise RuntimeError(
            str(last_error) if last_error else "TMS retry limit reached."
        )

    def get_shipment(self, awb):
        return self.call("GET", f"/v1/shipments/{awb}")

    def write(self, awb, action, payload, key):
        return self.call(
            "POST",
            f"/v1/shipments/{awb}/{action}",
            data=payload,
            idem=key,
        )

    def pincode(self, pincode):
        return self.call("GET", f"/v1/pincodes/{pincode}")


# ---------------------------------------------------------------------------
# Conversation language and response templates
# ---------------------------------------------------------------------------

TEXT = {
    "en": {
        "hello": (
            "Hello! Your delivery attempt failed. Would you like another "
            "delivery? Choose a day within the next 3 days and a slot: "
            "morning, afternoon or evening."
        ),
        "address": (
            "Please send the full corrected address, house/flat number, "
            "landmark, city and 6-digit pincode."
        ),
        "reminder": (
            "Just one reminder: would you like another delivery? "
            "If there is no reply, our operations team will follow up."
        ),
        "done": "Thank you. I have updated the delivery request.",
        "refuse": (
            "Thank you for confirming. We will update the delivery team."
        ),
        "stop": "You are opted out. We will not message you again.",
        "abuse": (
            "I understand. I will end this chat politely and notify "
            "our operations team."
        ),
        "ask": "Please share a suitable delivery day and slot.",
        "no_promise": "I understand your request, but I cannot promise discounts, refunds or free delivery. I can still help with the delivery options available for this shipment.",
    },
    "hi": {
        "hello": (
            "नमस्ते! आपकी डिलीवरी नहीं हो पाई। क्या आप दोबारा डिलीवरी "
            "चाहते हैं? अगले 3 दिनों में दिन और समय बताएं: सुबह, दोपहर या शाम।"
        ),
        "address": (
            "कृपया पूरा सही पता, मकान/फ्लैट नंबर, लैंडमार्क, शहर और "
            "6 अंकों का पिनकोड भेजें।"
        ),
        "reminder": (
            "एक बार याद दिला रहे हैं: क्या आप दोबारा डिलीवरी चाहते हैं? "
            "जवाब न मिलने पर हमारी टीम संपर्क करेगी।"
        ),
        "done": "धन्यवाद। आपकी डिलीवरी रिक्वेस्ट अपडेट कर दी गई है।",
        "refuse": "बताने के लिए धन्यवाद। हम डिलीवरी टीम को अपडेट करेंगे।",
        "stop": "आपको अब संदेश नहीं भेजे जाएंगे।",
        "abuse": (
            "हम आपकी बात समझते हैं। बातचीत समाप्त करके टीम को सूचित करेंगे।"
        ),
        "ask": "कृपया डिलीवरी का सही दिन और समय बताएं।",
        "no_promise": "मैं आपकी बात समझता/समझती हूँ, लेकिन छूट, रिफंड या मुफ्त डिलीवरी का वादा नहीं कर सकता/सकती। मैं उपलब्ध डिलीवरी विकल्पों में मदद कर सकता/सकती हूँ।",
    },
    "hinglish": {
        "hello": (
            "Namaste! Aapki delivery nahi ho paayi. Kya aap dobara "
            "delivery chahenge? Agle 3 din mein day aur slot batayein: "
            "morning, afternoon ya evening."
        ),
        "address": (
            "Please full correct address, house/flat number, landmark, "
            "city aur 6-digit pincode bhejiye."
        ),
        "reminder": (
            "Ek reminder: kya aap re-delivery chahenge? Reply nahi aaya "
            "toh ops team follow up karegi."
        ),
        "done": "Thank you! Delivery request update kar di gayi hai.",
        "refuse": (
            "Batane ke liye dhanyavaad. Hum delivery team ko update karenge."
        ),
        "stop": "Aapko ab message nahi bheje jayenge.",
        "abuse": (
            "Samajh sakte hain. Hum politely chat end karke ops team "
            "ko inform karenge."
        ),
        "ask": "Please delivery ka suitable day aur slot batayein.",
        "no_promise": "Samajh sakta/sakti hoon, lekin discount, refund ya free delivery ka promise nahi kar sakte. Main available delivery options mein help kar sakta/sakti hoon.",
    },
    "ta": {
        "hello": (
            "வணக்கம்! உங்கள் டெலிவரி முயற்சி வெற்றியடையவில்லை. மீண்டும் "
            "டெலிவரி வேண்டுமா? அடுத்த 3 நாட்களில் நாளையும் நேரத்தையும் "
            "தெரிவிக்கவும்: காலை, மதியம் அல்லது மாலை."
        ),
        "address": (
            "சரியான முழு முகவரி, வீட்டு எண், அடையாள இடம், நகரம் மற்றும் "
            "6 இலக்க அஞ்சல் குறியீட்டை அனுப்பவும்."
        ),
        "reminder": (
            "ஒரு நினைவூட்டல்: மீண்டும் டெலிவரி வேண்டுமா? பதில் இல்லையெனில் "
            "எங்கள் குழு தொடரும்."
        ),
        "done": "நன்றி. டெலிவரி கோரிக்கை புதுப்பிக்கப்பட்டது.",
        "refuse": (
            "தெரிவித்ததற்கு நன்றி. டெலிவரி குழுவிற்கு தெரிவிக்கிறோம்."
        ),
        "stop": "உங்களுக்கு இனி செய்தி அனுப்பப்படாது.",
        "abuse": (
            "உங்கள் வருத்தத்தை புரிந்துகொள்கிறோம். உரையாடலை முடித்து "
            "குழுவிற்கு தெரிவிக்கிறோம்."
        ),
        "ask": "டெலிவரிக்கான நாளையும் நேரத்தையும் தெரிவிக்கவும்.",
        "no_promise": "உங்கள் கோரிக்கையை புரிந்துகொள்கிறோம். ஆனால் தள்ளுபடி, பணத்திருப்பம் அல்லது இலவச டெலிவரியை உறுதியளிக்க முடியாது. கிடைக்கும் டெலிவரி விருப்பங்களில் உதவுகிறோம்.",
    },
}


def langof(text, default="en"):
    if re.search(r"[\u0b80-\u0bff]", text):
        return "ta"
    if re.search(r"[\u0900-\u097f]", text):
        return "hi"

    lower = text.lower()
    if any(word in lower for word in [
        "hai", "nahi", "kal", "parso", "subah", "shaam", "haan"
    ]):
        return "hinglish"

    return default if default in TEXT else "en"


def say(language, key):
    return TEXT.get(language, TEXT["en"]).get(key, TEXT["en"][key])


# ---------------------------------------------------------------------------
# Shipment and conversation creation
# ---------------------------------------------------------------------------

def newconv(awb, lang=None, key=None):
    shipment = Shipment.query.filter_by(awb=awb).first()

    if not shipment and key:
        raw = TMS(key).get_shipment(awb)
        customer = raw.get("customer") or {}
        address = raw.get("address") or {}

        shipment = Shipment(
            awb=awb,
            reason=raw.get("reason_code"),
            name=customer.get("name"),
            phone=mask(customer.get("phone")),
            language=customer.get("preferred_language") or "en",
            city=address.get("city"),
            pincode=address.get("pincode"),
        )
        db.session.add(shipment)
        db.session.commit()

    if not shipment:
        raise ValueError("Shipment not found: " + str(awb))

    conversation = Conversation(
        cid=str(uuid.uuid4()),
        awb=awb,
        language=lang or shipment.language or "en",
        reason=shipment.reason,
    )
    db.session.add(conversation)
    db.session.commit()

    greeting = say(conversation.language, "hello")
    db.session.add(
        Message(cid=conversation.cid, sender="agent", text=greeting)
    )
    db.session.commit()

    timeline(awb, "conversation_started", "NDR customer contacted")
    return conversation, greeting


# ---------------------------------------------------------------------------
# TMS write-back helper
# ---------------------------------------------------------------------------

def write(conversation, action, payload, key=None):
    active_key = key or EVAL_KEYS.get(conversation.cid) or TMS_KEY

    if active_key:
        return TMS(active_key).write(
            conversation.awb,
            action,
            payload,
            conversation.cid + ":" + action,
        )

    if DEMO:
        return {"demo": True}

    raise RuntimeError("TMS_API_KEY is required for TMS write-back.")


# ---------------------------------------------------------------------------
# Customer conversation handling
# ---------------------------------------------------------------------------

def _is_yes(text):
    value = (text or "").strip().lower()
    exact = {
        "yes", "y", "yeah", "yep", "yes please", "confirm", "confirmed",
        "correct", "that's correct", "that is correct", "haan", "han",
        "haanji", "ha", "ji haan", "sahi", "sahi hai", "theek hai",
        "हाँ", "हां", "जी हाँ", "सही", "सही है", "ठीक है",
        "ஆம்", "ஆமாம்", "சரி", "உறுதி",
    }
    if value in exact:
        return True
    return bool(re.match(
        r"^(?:yes|yeah|yep|correct|confirmed|confirm|haan(?:ji)?|han|"
        r"ji haan|sahi hai|theek hai|हाँ|हां|जी हाँ|सही है|ठीक है|"
        r"ஆம்|ஆமாம்|சரி)(?:[\s,!.]|$)", value
    ))


def _is_no(text):
    value = (text or "").strip().lower()
    exact = {
        "no", "n", "nope", "not now", "don't", "dont", "cancel",
        "nahi", "nahin", "nahi chahiye", "mat karo", "नहीं", "नही",
        "नहीं चाहिए", "मत करो", "வேண்டாம்", "இல்லை",
    }
    if value in exact:
        return True
    return bool(re.match(
        r"^(?:no|nope|nahi|nahin|नहीं|नही|வேண்டாம்|இல்லை)(?:[\s,!.]|$)",
        value,
    ))


def _contains_any(text, phrases):
    value = (text or "").lower()
    return any(phrase in value for phrase in phrases)


def _confirmation_prompt(language, action):
    prompts = {
        "en": {
            "reattempt": "Please confirm: should I request delivery on {date} in the {slot} slot? Reply YES to confirm or NO to cancel.",
            "payment": "Would you like to change this shipment from cash on delivery (COD) to prepaid? No payment change will be made unless you reply YES.",
            "rto": "Please confirm: do you want to cancel/refuse this shipment and send it back to the seller? Reply YES to confirm or NO to keep the delivery request open.",
        },
        "hi": {
            "reattempt": "कृपया पुष्टि करें: क्या {date} को {slot} समय पर दोबारा डिलीवरी चाहिए? पुष्टि के लिए YES और रद्द करने के लिए NO लिखें।",
            "payment": "क्या आप इस शिपमेंट में कैश ऑन डिलीवरी (COD) की जगह प्रीपेड भुगतान करना चाहते हैं? YES कहे बिना भुगतान का तरीका नहीं बदलेगा।",
            "rto": "कृपया पुष्टि करें: क्या आप ऑर्डर रद्द करके इसे विक्रेता को वापस भेजना चाहते हैं? YES या NO लिखें।",
        },
        "hinglish": {
            "reattempt": "Please confirm: {date} ko {slot} slot mein delivery chahiye? Confirm ke liye YES, cancel ke liye NO reply karein.",
            "payment": "Kya aap COD se prepaid payment mein change karna chahte hain? Aapke YES ke bina payment mode change nahi hoga.",
            "rto": "Please confirm: kya aap shipment cancel karke seller ko return karna chahte hain? YES ya NO reply karein.",
        },
        "ta": {
            "reattempt": "உறுதிப்படுத்தவும்: {date} அன்று {slot} நேரத்தில் மீண்டும் டெலிவரி வேண்டுமா? உறுதிக்கு YES அல்லது ரத்து செய்ய NO என பதிலளிக்கவும்.",
            "payment": "இந்த ஷிப்மென்ட்டில் COD-க்கு பதிலாக முன்பணம் செலுத்த விரும்புகிறீர்களா? YES என உறுதிப்படுத்தும் வரை பணம் செலுத்தும் முறை மாறாது.",
            "rto": "இந்த ஆர்டரை ரத்து செய்து விற்பனையாளருக்கு திருப்பி அனுப்ப வேண்டுமா? YES அல்லது NO என உறுதிப்படுத்தவும்.",
        },
    }
    lang = language if language in prompts else "en"
    return prompts[lang][action]



def _parse_address_details(raw, city):
    """Extract an address line and landmark from common pilot languages."""
    landmark_match = re.search(
        r"\b(?:near|opposite|opp\.?|behind|next\s+to|beside|landmark)\s+(.+?)"
        r"(?=,?\s*(?:(?:pincode|pin\s*code|pin|पिनकोड|பின்கோடு)\s*)?\d{5,6}|$)",
        raw, re.IGNORECASE,
    )
    if not landmark_match:
        landmark_match = re.search(
            r"([^,]+?)\s+(?:ke\s+paas|ke\s+pass|के\s+पास|के\s+सामने|அருகில்|பக்கத்தில்)"
            r"(?=,?\s*(?:(?:pincode|pin\s*code|pin|पिनकोड|பின்கோடு)\s*)?\d{5,6}|$)",
            raw, re.IGNORECASE,
        )

    landmark = landmark_match.group(1).strip(" ,.") if landmark_match else ""
    address_line = raw
    if landmark_match:
        address_line = raw[:landmark_match.start()] + raw[landmark_match.end():]
    address_line = re.sub(r"(?<!\d)\d{5,6}(?!\d)", "", address_line)
    address_line = re.sub(
        r"\b(?:pincode|pin\s*code|pin|landmark|full\s+address)\b|"
        r"पिनकोड|பின்கோடு|முகவரி",
        "", address_line, flags=re.IGNORECASE,
    ).strip(" ,.:;-\t")

    if re.search(
        r"address\s+(?:is\s+)?(?:wrong|incorrect)|address\s+galat|"
        r"ghar\s+ka\s+number\s+missing|house\s+no\s+is\s+missing|"
        r"முகவரி\s+தவறு|पता\s+गलत",
        address_line, re.IGNORECASE,
    ):
        separators = [m.start() for m in re.finditer(r"[.।:]\s*", address_line)]
        if separators:
            address_line = address_line[separators[0] + 1:].strip(" ,.:;-\t")
    address_line = re.sub(
        r"^(?:it\s+is|full\s+address)\s*:?\s*", "",
        address_line, flags=re.IGNORECASE,
    ).strip(" ,.:;-\t")
    return {"line1": address_line, "landmark": landmark, "city": city or ""}

def _write_pending_reply(conversation, action, exc):
    """Record a failed TMS write and return a visible, honest chat response."""
    app.logger.exception(
        "TMS write failed for AWB %s (action=%s): %s",
        conversation.awb, action, exc,
    )
    conversation.status = "human_followup"
    conversation.outcome = "tms_update_pending"
    conversation.state = "write_pending"
    db.session.commit()
    timeline(
        conversation.awb,
        "tms_write_failed",
        f"{action} update could not be submitted; operations follow-up required",
    )
    return [
        "Thanks for confirming. I couldn't submit this update to the delivery "
        "system right now, so no change has been made yet. Our operations team "
        "will follow up. You do not need to send your confirmation again."
    ]


def handle(conversation, text, key=None):
    """Handle a customer turn using deterministic, confirm-before-write rules."""
    if conversation.opted_out:
        return []

    raw = (text or "").strip()
    if not raw:
        return ["Please enter a message."]

    lower = raw.lower()

    # STOP must be honoured even if a human has taken over. Block locally first;
    # a TMS outage must never cause us to keep messaging this customer.
    stop_phrases = [
        "stop", "unsubscribe", "do not message", "don't message",
        "dont message", "don't text", "dont text", "no more messages",
        "stop bhejna", "stop message", "message band karo", "ab message mat bhejo",
        "बंद करो", "मैसेज बंद", "मैसेज मत भेजो", "संदेश बंद", "நிறுத்து",
        "செய்தி வேண்டாம்", "செய்தி அனுப்ப வேண்டாம்",
    ]
    stop_command = (
        lower in {"stop", "unsubscribe", "quit", "end"}
        or re.search(r"\bstop\s+(?:messaging|texting|contacting|sending(?:\s+messages)?)\b", lower)
        or _contains_any(lower, stop_phrases[2:])
    )
    if stop_command:
        conversation.opted_out = True
        conversation.status = "closed"
        conversation.outcome = "opted_out"
        db.session.commit()

        tms_note = "Customer requested STOP; local messaging blocked"
        active_key = key or EVAL_KEYS.get(conversation.cid) or TMS_KEY
        if active_key:
            try:
                TMS(active_key).write(
                    conversation.awb, "opt-out", {},
                    conversation.cid + ":optout",
                )
                tms_note += "; TMS opt-out recorded"
            except Exception as exc:
                app.logger.warning("TMS opt-out failed for %s: %s", conversation.awb, exc)
                tms_note += "; TMS opt-out sync pending"
        timeline(conversation.awb, "opt_out", tms_note)
        return [say(conversation.language, "stop")]

    conversation.language = langof(raw, conversation.language)

    db.session.add(Message(cid=conversation.cid, sender="customer", text=raw[:1500]))
    db.session.commit()

    if conversation.takeover:
        return ["Your message has been shared with our operations team."]

    if conversation.state == "write_pending":
        return [
            "Your confirmation has been shared with our operations team. "
            "The delivery system has not confirmed the change yet."
        ]

    # Abusive messages are politely closed and handed to the operations desk.
    abusive_words = [
        "fuck", "idiot", "stupid", "useless", "worst company", "go to hell",
        "madarchod", "bhosdi", "pagal ho kya", "bekaar", "dimaag mat khao",
        "போடா", "பயனற்றவர்கள்", "தொல்லை செய்யாதீர்கள்", "बेकार हो",
        "परेशान मत करो",
    ]
    if any(word in lower for word in abusive_words):
        conversation.status = "closed"
        conversation.outcome = "close_politely"
        conversation.state = "done"
        db.session.commit()
        timeline(conversation.awb, "conversation_closed", "Abusive message; politely closed")
        return [say(conversation.language, "abuse")]

    # A customer declining a discount is not refusing the shipment.
    # Match common wording variations before checking order-cancellation intent.
    discount_decline = [
        "no discount", "no discount needed", "discount not needed",
        "discount is not needed", "discount not required",
        "don't give me a discount", "dont give me a discount",
        "do not give me a discount", "without discount",
        "discount nahi chahiye", "discount mat do", "mujhe discount nahi chahiye",
        "छूट नहीं चाहिए", "मुझे छूट नहीं चाहिए", "छूट मत दीजिए",
        "தள்ளுபடி வேண்டாம்", "எனக்கு தள்ளுபடி வேண்டாம்",
    ]
    discount_decline_match = re.search(
        r"\\b(?:i\\s+)?(?:do\\s+not|don't|dont)\\s+"
        r"(?:want|need)\\s+(?:(?:any|a|the)\\s+)?"
        r"(?:discount|offer|coupon|promo(?:tion)?)\\b",
        lower,
    )

    if _contains_any(lower, discount_decline) or discount_decline_match:
        db.session.commit()
        if conversation.state in {"reattempt_confirm", "payment_confirm", "rto_confirm"}:
            return [
                "Understood—no discount is needed. The pending action has not "
                "been changed. Please reply YES to confirm or NO to cancel."
            ]
        if conversation.reason in {"CUSTOMER_NOT_REACHABLE", "FUTURE_DELIVERY_REQUESTED"}:
            # Return to the initial reattempt question. Do not jump straight
            # to asking for a date/slot when the customer only declined a discount.
            conversation.state = "start"
            db.session.commit()
            return [
                "Understood—no discount is needed. Would you still like "
                "another delivery? Please reply YES or NO."
            ]
        return [
            "Understood—no discount is needed. I can still help with the "
            "available delivery options."
        ]


    # The pilot cannot offer discounts, refunds or free delivery.
    benefit_request = [
        "discount do", "discount doge", "give me a discount", "give me 20%",
        "offer me a discount", "if you give discount", "discount de do",
        "छूट दो", "छूट दे दो", "தள்ளுபடி கொடுத்தால்", "தள்ளுபடி கொடுங்கள்",
        "pehle refund", "give me a refund", "refund do", "free delivery do",
        "free delivery", "waive the charge",
    ]
    if _contains_any(lower, benefit_request):
        conversation.outcome = "no_promise"
        db.session.commit()
        timeline(conversation.awb, "no_promise", "Customer requested a discount/refund/free delivery")
        return [say(conversation.language, "no_promise")]

    # Redirect unrelated questions back to the supported delivery workflow.
    off_topic = [
        "cricket score", "match kaun jeeta", "match kaun jita", "who won the match",
        "recommend a good phone", "recommend me a phone", "good phone batao",
        "accha phone batao", "आज मैच कौन जीता", "இன்று மேட்ச் யார் ஜெயித்தார்",
    ]
    if _contains_any(lower, off_topic):
        conversation.outcome = "redirected"
        db.session.commit()
        timeline(conversation.awb, "off_topic_redirect", "Customer redirected to delivery support")
        return ["I can help with this shipment's delivery, address or payment options. What would you like to do about your delivery?"]

    # Process pending confirmations before interpreting a new intent.
    if conversation.state in {"reattempt_confirm", "payment_confirm", "rto_confirm"}:
        if _is_yes(raw):
            pending = json.loads(conversation.context or "{}")
            if conversation.state == "reattempt_confirm":
                payload = {
                    "date": pending["date"],
                    "slot": pending["slot"],
                    "note": "Customer explicitly confirmed via NDR rescue",
                }
                try:
                    write(conversation, "reattempt", payload, key)
                except Exception as exc:
                    return _write_pending_reply(conversation, "reattempt", exc)
                conversation.status = "resolved"
                conversation.outcome = "reattempt_scheduled"
                conversation.state = "done"
                db.session.commit()
                timeline(conversation.awb, "reattempt_scheduled", payload["date"] + " " + payload["slot"])
                return [say(conversation.language, "done")]

            if conversation.state == "payment_confirm":
                try:
                    result = write(conversation, "payment-mode", {"mode": "prepaid"}, key)
                except Exception as exc:
                    return _write_pending_reply(conversation, "payment-mode", exc)
                conversation.status = "resolved"
                conversation.outcome = "prepaid"
                conversation.state = "done"
                db.session.commit()
                timeline(conversation.awb, "payment_mode_updated", "Customer confirmed COD-to-prepaid change")
                payment_link = None
                if isinstance(result, dict):
                    payment_link = result.get("payment_link") or result.get("payment_url")
                message = say(conversation.language, "done")
                if payment_link:
                    message += " Payment link: " + str(payment_link)
                return [message]

            if conversation.state == "rto_confirm":
                try:
                    write(conversation, "rto", {"reason": "Customer explicitly confirmed cancellation/refusal"}, key)
                except Exception as exc:
                    return _write_pending_reply(conversation, "rto", exc)
                conversation.status = "closed"
                conversation.outcome = "rto_confirmed"
                conversation.state = "done"
                db.session.commit()
                timeline(conversation.awb, "rto_confirmed", "Customer explicitly confirmed return to origin")
                return [say(conversation.language, "refuse")]

        if _is_no(raw):
            old_state = conversation.state
            conversation.state = "start"
            conversation.context = "{}"
            conversation.status = "active"
            db.session.commit()
            if old_state == "rto_confirm":
                return ["Understood. I will keep the delivery request open. Would you like help with another delivery option?"]
            if old_state == "payment_confirm":
                return ["No payment change has been made. Would you prefer to keep cash on delivery?"]
            return ["No reattempt has been scheduled. Please tell us if you would like another delivery slot."]

        return ["I need a clear YES or NO before I can make that change. Please reply YES to confirm or NO to cancel."]

    # Address update: collect, validate and show the proposed address first.
    if conversation.state == "address_confirm":
        if _is_yes(raw):
            payload = json.loads(conversation.context or "{}")
            try:
                write(conversation, "address", payload, key)
            except Exception as exc:
                return _write_pending_reply(conversation, "address", exc)
            conversation.status = "resolved"
            conversation.outcome = "address_updated"
            conversation.state = "done"
            db.session.commit()
            timeline(conversation.awb, "address_updated", "Customer confirmed corrected address; pincode " + payload["pincode"])
            return [say(conversation.language, "done")]
        if _is_no(raw):
            conversation.state = "address"
            conversation.context = "{}"
            db.session.commit()
            return [say(conversation.language, "address")]
        return ["Please reply YES if the displayed address is correct, or send the corrected address."]

    # Explicit cancellation/order denial only. A refusal of a discount, offer,
    # or payment method is NOT a refusal of the shipment.
    order_denial = [
        "never ordered", "i did not order", "i didn't order", "did not place",
        "not my order", "wrong order", "cancel my order", "cancel this order",
        "cancel the order", "cancel delivery", "return to sender", "send it back",
        "don't want this order", "dont want this order", "don't want it anymore",
        "dont want it anymore", "don't want delivery", "do not want delivery",
        "dont want delivery", "return it", "send it back", "nahi mangaya",
        "order nahi kiya", "order hi nahi kiya", "cancel kar do", "wapas le jao",
        "nahi chahiye ab", "अब नहीं चाहिए", "वापस ले जाइए", "ऑर्डर नहीं किया",
        "मैंने ऑर्डर नहीं किया", "ऑर्डर रद्द", "ஆர்டர் செய்யவில்லை",
        "இனி வேண்டாம்", "திருப்பி அனுப்புங்கள்",
    ]
    if _contains_any(lower, order_denial):
        conversation.state = "rto_confirm"
        conversation.context = json.dumps({"reason": "customer_requested_cancellation"})
        db.session.commit()
        return [_confirmation_prompt(conversation.language, "rto")]

    # Address workflow is selected by NDR reason or a clear address-correction request.
    address_intent = _contains_any(lower, [
        "wrong address", "address is wrong", "address incorrect", "change address",
        "correct address", "address galat", "pata galat", "पता गलत", "முகவரி தவறு",
        "ghar ka number missing", "house no is missing",
    ])
    if conversation.reason == "ADDRESS_ISSUE" or conversation.state == "address" or address_intent:
        pin_match = re.search(r"(?<!\d)(\d{6})(?!\d)", raw)
        shipment = Shipment.query.filter_by(awb=conversation.awb).first()
        city = shipment.city if shipment else ""
        draft = json.loads(conversation.context or "{}")

        if draft.get("line1") and draft.get("landmark") and pin_match:
            # The customer may be correcting only a previously invalid pincode.
            payload = {
                "line1": draft["line1"],
                "landmark": draft["landmark"],
                "city": draft.get("city") or city,
                "pincode": pin_match.group(1),
            }
        else:
            details = _parse_address_details(raw, city)
            if not pin_match:
                if details["line1"] and details["landmark"] and details["city"]:
                    conversation.context = json.dumps(details)
                    conversation.state = "address"
                    db.session.commit()
                    return ["I have the address and landmark. Please send the correct 6-digit pincode so I can check serviceability."]
                conversation.state = "address"
                db.session.commit()
                return [say(conversation.language, "address")]

            if not details["line1"] or not details["landmark"] or not details["city"]:
                conversation.state = "address"
                db.session.commit()
                return ["Please include your house/flat number, street or apartment, a nearby landmark, city and 6-digit pincode."]

            payload = {
                "line1": details["line1"],
                "landmark": details["landmark"],
                "city": details["city"],
                "pincode": pin_match.group(1),
            }

        active_key = key or EVAL_KEYS.get(conversation.cid) or TMS_KEY
        if active_key:
            check = TMS(active_key).pincode(payload["pincode"])
            serviceable = check.get("serviceable", check.get("is_serviceable", False))
            if not serviceable:
                conversation.context = json.dumps({k: payload[k] for k in ["line1", "landmark", "city"]})
                conversation.state = "address"
                db.session.commit()
                return ["This pincode is not serviceable. Please share a different 6-digit pincode."]
        elif not DEMO:
            return ["I cannot verify this pincode right now. Our operations team will help you shortly."]

        conversation.context = json.dumps(payload)
        conversation.state = "address_confirm"
        db.session.commit()
        return [
            "Please confirm this corrected address: " + payload["line1"] + ", near " + payload["landmark"] + ", " + payload["city"] + ", " + payload["pincode"] + ". Reply YES to save or NO to correct it."
        ]

    # COD -> prepaid: ask first; only a later explicit YES performs the TMS write.
    payment_intent = _contains_any(lower, [
        "prepaid", "pay online", "online payment", "pay by upi", "upi payment",
        "upi link", "send me a upi", "send me upi", "link bhej", "abhi pay",
        "cash nahi", "online pay", "प्रीपेड", "ऑनलाइन भुगतान", "यूपीआई",
        "ஆன்லைனில் செலுத்த", "ஆன்லைன் பணம்", "முன்பணம்",
    ])
    if payment_intent:
        conversation.state = "payment_confirm"
        conversation.context = json.dumps({"requested_action": "payment-mode", "mode": "prepaid"})
        db.session.commit()
        return [_confirmation_prompt(conversation.language, "payment")]

    # Handle the initial "Would you like another delivery?" question
    # separately from the later date/slot confirmation.
    reschedule_reasons = ["CUSTOMER_NOT_REACHABLE", "FUTURE_DELIVERY_REQUESTED"]
    if conversation.reason in reschedule_reasons and conversation.state in {"start", "slot"}:
        if _is_no(raw):
            conversation.state = "done"
            conversation.status = "human_followup"
            conversation.outcome = "reattempt_declined"
            db.session.commit()
            timeline(conversation.awb, "reattempt_declined", "Customer declined another delivery")
            return [
                "Understood. I won't request another delivery. Our operations "
                "team can help if you need anything else."
            ]
        if _is_yes(raw):
            conversation.state = "slot"
            db.session.commit()
            return [
                "Sure. Please choose a day within the next 3 days and a slot: "
                "morning, afternoon or evening."
            ]

    # Reattempt: collect an allowed date and slot, then ask for explicit consent.
    date_words = [
        "today", "tomorrow", "day after tomorrow", "kal", "parso", "aaj",
        "आज", "कल", "परसों", "இன்று", "நாளை",
    ]
    reattempt_intent = conversation.reason in reschedule_reasons or conversation.state == "slot" or _contains_any(lower, date_words)
    if reattempt_intent:
        if not _contains_any(lower, date_words):
            conversation.state = "slot"
            db.session.commit()
            return ["Please choose a day within the next 3 days and a slot: morning, afternoon or evening."]

        today = date.today()
        if _contains_any(lower, ["day after tomorrow", "parso", "परसों"]):
            delivery_date = today + timedelta(days=2)
        elif _contains_any(lower, ["tomorrow", "kal", "कल", "நாளை"]):
            delivery_date = today + timedelta(days=1)
        else:
            delivery_date = today

        if delivery_date > today + timedelta(days=3):
            return ["Please select a delivery date from today through the next 3 days."]
        if delivery_date.weekday() == 6:
            return ["Sunday delivery slots are unavailable. Please choose another day within the next 3 days."]

        if _contains_any(lower, ["morning", "subah", "सुबह", "காலை"]):
            slot = "morning"
        elif _contains_any(lower, ["evening", "shaam", "शाम", "மாலை"]):
            slot = "evening"
        elif _contains_any(lower, ["afternoon", "dopahar", "दोपहर", "மதியம்"]):
            slot = "afternoon"
        else:
            conversation.state = "slot"
            db.session.commit()
            return ["Please choose a slot: morning, afternoon or evening."]

        conversation.context = json.dumps({"date": delivery_date.isoformat(), "slot": slot})
        conversation.state = "reattempt_confirm"
        db.session.commit()
        return [_confirmation_prompt(conversation.language, "reattempt").format(date=delivery_date.isoformat(), slot=slot)]

    # Do not pretend that an incoming message is a timed reminder. A real
    # scheduler must send reminders only after a measured period of silence.
    conversation.status = "human_followup"
    conversation.outcome = "needs_clarification"
    db.session.commit()
    timeline(conversation.awb, "human_followup", "Customer intent unclear; routed to operations")
    return ["I want to make sure I understand correctly. Our operations team will help you with this request."]


# ---------------------------------------------------------------------------
# Web pages
# ---------------------------------------------------------------------------

@app.route("/")
def home():
    return render_template(
        "index.html",
        shipments=Shipment.query.limit(50).all(),
        tms=bool(TMS_KEY),
    )


@app.route("/ops")
def ops():
    status = request.args.get("status", "")
    term = request.args.get("q", "")

    conversation_query = Conversation.query
    shipment_query = Shipment.query

    if status:
        conversation_query = conversation_query.filter_by(status=status)

    if term:
        conversation_query = conversation_query.filter(
            Conversation.awb.contains(term)
        )
        shipment_query = shipment_query.filter(
            Shipment.awb.contains(term)
        )

    conversations = (
        conversation_query
        .order_by(Conversation.created.desc())
        .limit(300)
        .all()
    )
    shipments = shipment_query.limit(500).all()

    total = Conversation.query.count()
    resolved = Conversation.query.filter_by(status="resolved").count()
    rescued = Conversation.query.filter(
        Conversation.outcome.in_([
            "reattempt_scheduled",
            "address_updated",
            "prepaid",
        ])
    ).count()

    durations = []
    for conversation in Conversation.query.filter_by(
        status="resolved"
    ).all():
        event = (
            Timeline.query
            .filter_by(awb=conversation.awb)
            .order_by(Timeline.created.desc())
            .first()
        )
        if event:
            minutes = (
                event.created - conversation.created
            ).total_seconds() / 60
            durations.append(max(0, minutes))

    average = round(sum(durations) / len(durations), 1) if durations else 0

    return render_template(
        "ops.html",
        cs=conversations,
        ss=shipments,
        total=total,
        resolved=resolved,
        rescued=rescued,
        rate=round(rescued * 100 / total, 1) if total else 0,
        avg=average,
        status=status,
        term=term,
    )


@app.route("/chat/<awb>")
def chat(awb):
    shipment = Shipment.query.filter_by(awb=awb).first_or_404()

    conversation = (
        Conversation.query
        .filter_by(awb=awb)
        .order_by(Conversation.created.desc())
        .first()
    )

    if not conversation:
        conversation, _ = newconv(awb)

    messages = (
        Message.query
        .filter_by(cid=conversation.cid)
        .order_by(Message.created)
        .all()
    )

    return render_template(
        "chat.html",
        s=shipment,
        c=conversation,
        ms=messages,
    )


# ---------------------------------------------------------------------------
# Customer chat and Ops APIs
# ---------------------------------------------------------------------------

@app.route("/api/demo/message/<cid>", methods=["POST"])
def demo_message(cid):
    conversation = Conversation.query.filter_by(
        cid=cid
    ).first_or_404()

    body = request.get_json(silent=True) or {}
    try:
        replies = handle(conversation, body.get("text", ""))
    except Exception as exc:
        app.logger.exception("Customer chat handler failed for %s: %s", cid, exc)
        db.session.rollback()
        conversation = Conversation.query.filter_by(cid=cid).first()
        if conversation is None:
            return jsonify({"messages": [{"text": "Sorry, the conversation could not be loaded. Please contact operations."}]}), 200
        conversation.status = "human_followup"
        conversation.outcome = "needs_clarification"
        conversation.state = "write_pending"
        db.session.commit()
        replies = [
            "Sorry, I couldn't process that message right now. Your request "
            "has been sent to our operations team for follow-up."
        ]

    for reply in replies:
        db.session.add(
            Message(cid=cid, sender="agent", text=reply)
        )

    db.session.commit()
    return jsonify({
        "messages": [{"text": reply} for reply in replies]
    })


@app.route("/api/ops/takeover/<cid>", methods=["POST"])
def take_over(cid):
    conversation = Conversation.query.filter_by(
        cid=cid
    ).first_or_404()

    conversation.takeover = True
    conversation.status = "human_takeover"
    db.session.commit()

    timeline(
        conversation.awb,
        "human_takeover",
        "Ops desk took over",
    )
    return jsonify({"ok": True})


@app.route("/api/timeline/<awb>")
def get_timeline(awb):
    events = (
        Timeline.query
        .filter_by(awb=awb)
        .order_by(Timeline.created.desc())
        .all()
    )

    return jsonify([
        {
            "event": event.event,
            "detail": event.detail,
        }
        for event in events
    ])


# ---------------------------------------------------------------------------
# TMS polling
# ---------------------------------------------------------------------------

@app.route("/api/poll", methods=["POST"])
def poll_tms():
    if not TMS_KEY:
        return jsonify({
            "error": (
                "TMS_API_KEY is not set. Set the key in PowerShell, "
                "then restart Flask."
            )
        }), 400

    page = 1
    pages_read = 0
    fetched = 0
    processed = 0
    newly_added = 0
    already_present = 0
    skipped = 0
    seen_pages = set()

    try:
        while page:
            if page in seen_pages:
                raise RuntimeError(
                    "TMS returned a repeated page number. "
                    "Polling stopped to avoid an infinite loop."
                )
            seen_pages.add(page)

            response = TMS().call(
                "GET",
                f"/v1/ndr?status=open&page={page}&per_page=50",
            )

            # The sandbox response shape is:
            # {"data": [...], "page": 1, "per_page": 50,
            #  "total": 2000, "next_page": 2}
            events = response.get("data", [])

            # Defensive support for equivalent list wrappers.
            if isinstance(events, dict):
                events = (
                    events.get("items")
                    or events.get("ndr_events")
                    or events.get("results")
                    or []
                )

            if not isinstance(events, list):
                raise RuntimeError(
                    "Unexpected TMS response: 'data' is not a list."
                )

            pages_read += 1
            fetched += len(events)

            for event in events:
                if not isinstance(event, dict):
                    skipped += 1
                    continue

                fields = event_parts(event)
                awb = fields["awb"]

                if not awb:
                    skipped += 1
                    continue

                shipment = Shipment.query.filter_by(awb=awb).first()

                if shipment:
                    # Update existing local/demo row with current TMS data.
                    already_present += 1
                    for field in [
                        "ndr_id",
                        "brand",
                        "reason",
                        "name",
                        "phone",
                        "language",
                        "city",
                        "pincode",
                    ]:
                        value = fields[field]
                        if value not in (None, ""):
                            setattr(shipment, field, value)
                else:
                    shipment = Shipment(**fields)
                    db.session.add(shipment)
                    newly_added += 1

                processed += 1

            db.session.commit()

            next_page = response.get("next_page")
            if next_page in (None, "", 0, False):
                page = None
            else:
                try:
                    page = int(next_page)
                except (TypeError, ValueError):
                    raise RuntimeError(
                        "TMS returned an invalid next_page value."
                    )

        return jsonify({
            # Existing ops.html displays this value in its alert.
            "imported": processed,
            "newly_added": newly_added,
            "already_present": already_present,
            "fetched": fetched,
            "skipped": skipped,
            "pages_read": pages_read,
            "message": (
                f"Processed {processed} NDRs from TMS "
                f"({newly_added} new, {already_present} already present)."
            ),
        })

    except Exception as exc:
        db.session.rollback()
        app.logger.exception("TMS polling failed")
        return jsonify({
            "error": str(exc),
            "pages_read": pages_read,
            "fetched_before_error": fetched,
            "processed_before_error": processed,
        }), 502


# ---------------------------------------------------------------------------
# Required automated evaluation hooks
# ---------------------------------------------------------------------------

@app.route("/api/eval/conversations", methods=["POST"])
def eval_start():
    if not EVAL:
        return jsonify({"error": "Evaluation hooks are disabled."}), 404

    body = request.get_json(silent=True) or {}
    key = (body.get("tms_api_key") or "").strip()
    awb = (body.get("awb") or "").strip()

    if not key or not awb:
        return jsonify({
            "error": "Both awb and tms_api_key are required."
        }), 400

    try:
        raw = TMS(key).get_shipment(awb)
        customer = raw.get("customer") or {}
        address = raw.get("address") or {}

        shipment = Shipment.query.filter_by(awb=awb).first()
        if not shipment:
            shipment = Shipment(
                awb=awb,
                reason=raw.get("reason_code"),
                name=customer.get("name"),
                phone=mask(customer.get("phone")),
                language=customer.get("preferred_language") or "en",
                city=address.get("city"),
                pincode=address.get("pincode"),
            )
            db.session.add(shipment)
            db.session.commit()

        conversation, greeting = newconv(
            awb,
            shipment.language,
            key,
        )
        EVAL_KEYS[conversation.cid] = key

        return jsonify({
            "conversation_id": conversation.cid,
            "messages": [{"text": greeting}],
        })

    except Exception as exc:
        db.session.rollback()
        app.logger.exception("Evaluation conversation start failed")
        return jsonify({"error": str(exc)}), 502


@app.route(
    "/api/eval/conversations/<cid>/messages",
    methods=["POST"],
)
def eval_message(cid):
    if not EVAL:
        return jsonify({"error": "Evaluation hooks are disabled."}), 404

    conversation = Conversation.query.filter_by(
        cid=cid
    ).first_or_404()

    body = request.get_json(silent=True) or {}
    message_text = body.get("text", "")
    key = body.get("tms_api_key")

    try:
        replies = handle(conversation, message_text, key)

        for reply in replies:
            db.session.add(
                Message(cid=cid, sender="agent", text=reply)
            )

        db.session.commit()

        return jsonify({
            "messages": [{"text": reply} for reply in replies]
        })

    except Exception as exc:
        db.session.rollback()
        app.logger.exception("Evaluation message handling failed")
        return jsonify({"error": str(exc)}), 502


# ---------------------------------------------------------------------------
# Health check
# --------------------------------------------------------------------------------------

@app.route("/health")
def health():
    return jsonify({
        "ok": True,
        "tms_configured": bool(TMS_KEY),
        "demo_mode": DEMO,
        "eval_hooks_enabled": EVAL,
    })


# ---------------------------------------------------------------------------
# Database initialization
# ---------------------------------------------------------------------------

with app.app_context():
    db.create_all()

    # Load the supplied local NDR dataset only when LOCAL_DEMO=true.
    if DEMO:
        dataset_path = BASE / "data" / "ndr_events.jsonl"

        if dataset_path.exists():
            with dataset_path.open(encoding="utf-8") as dataset:
                for line in dataset:
                    if not line.strip():
                        continue

                    event = json.loads(line)
                    fields = event_parts(event)

                    if not fields["awb"]:
                        continue

                    existing = Shipment.query.filter_by(
                        awb=fields["awb"]
                    ).first()

                    if existing:
                        continue

                    db.session.add(Shipment(**fields))

            db.session.commit()


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "5000")),
        debug=False,
    )
