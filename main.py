import os
import httpx
from fastapi import FastAPI, Request
from pydantic import BaseModel
from typing import Optional
import sendgrid
from sendgrid.helpers.mail import Mail
from twilio.rest import Client

app = FastAPI(title="Buyer Readiness Triage System")

# Environment Variables
SENDGRID_API_KEY = os.getenv("SENDGRID_API_KEY")
TWILIO_ACCOUNT_SID = os.getenv("TWILIO_ACCOUNT_SID")
TWILIO_AUTH_TOKEN = os.getenv("TWILIO_AUTH_TOKEN")
TWILIO_PHONE_NUMBER = os.getenv("TWILIO_PHONE_NUMBER")
FROM_EMAIL = os.getenv("FROM_EMAIL")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_BOT_TOKEN_BACKUP = os.getenv("TELEGRAM_BOT_TOKEN_BACKUP")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

TELEGRAM_API_BASE = "https://api.telegram.org/bot"

# In-memory lead store — resets on restart, fine for v1
leads_db: dict[int, dict] = {}
lead_counter = 0

CLASSIFICATION_EMOJI = {"GREEN": "🟢", "YELLOW": "🟡", "RED": "🔴"}


class Lead(BaseModel):
    name: str
    email: str
    phone: str
    pre_approved: Optional[bool] = False
    timeline_months: Optional[int] = 12
    has_agent: Optional[bool] = False
    budget: Optional[int] = 0
    notes: Optional[str] = ""


def classify_lead(lead: Lead) -> str:
    score = 0
    if lead.pre_approved:
        score += 3
    if lead.timeline_months and lead.timeline_months <= 3:
        score += 3
    elif lead.timeline_months and lead.timeline_months <= 6:
        score += 2
    elif lead.timeline_months and lead.timeline_months <= 12:
        score += 1
    if lead.has_agent:
        score += 1
    if lead.budget and lead.budget >= 200000:
        score += 2
    if score >= 6:
        return "GREEN"
    elif score >= 3:
        return "YELLOW"
    else:
        return "RED"


def send_email(to_email, name, classification):
    messages = {
        "GREEN": {"subject": "Ready to Buy!", "body": f"Hi {name}, you are ready to start your home search!"},
        "YELLOW": {"subject": "Almost Ready!", "body": f"Hi {name}, let us help you get ready to buy."},
        "RED": {"subject": "Start Your Journey", "body": f"Hi {name}, here are resources to help you prepare."}
    }
    msg_data = messages.get(classification, messages["RED"])
    sg = sendgrid.SendGridAPIClient(api_key=SENDGRID_API_KEY)
    message = Mail(from_email=FROM_EMAIL, to_emails=to_email,
                   subject=msg_data["subject"], plain_text_content=msg_data["body"])
    sg.send(message)


def send_sms(to_phone, name, classification):
    messages = {
        "GREEN": f"Hi {name}! You are a GREEN buyer - ready to go!",
        "YELLOW": f"Hi {name}! You are a YELLOW buyer - almost ready!",
        "RED": f"Hi {name}! Check your email for homebuying resources."
    }
    client = Client(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)
    client.messages.create(body=messages.get(classification, messages["RED"]),
                           from_=TWILIO_PHONE_NUMBER, to=to_phone)


async def send_telegram(chat_id: str | int, text: str) -> None:
    tokens = [t for t in [TELEGRAM_BOT_TOKEN, TELEGRAM_BOT_TOKEN_BACKUP] if t]
    if not tokens:
        print("Telegram error: no bot token configured")
        return
    async with httpx.AsyncClient(timeout=10) as client:
        for i, token in enumerate(tokens):
            resp = await client.post(
                f"{TELEGRAM_API_BASE}{token}/sendMessage",
                json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
            )
            if resp.json().get("ok"):
                return
            label = "primary" if i == 0 else "backup"
            print(f"Telegram API error ({label} token): {resp.status_code} {resp.text}")
    print("Telegram error: all tokens failed")


async def notify_telegram_new_lead(lead_id: int, lead: Lead, classification: str) -> None:
    emoji = CLASSIFICATION_EMOJI[classification]
    budget_fmt = f"${lead.budget:,}" if lead.budget else "Not specified"
    text = (
        f"<b>New Lead Classified</b>\n\n"
        f"ID: <code>#{lead_id}</code>\n"
        f"Name: {lead.name}\n"
        f"Status: {emoji} <b>{classification}</b>\n"
        f"Budget: {budget_fmt}\n"
        f"Timeline: {lead.timeline_months} month(s)\n"
        f"Pre-approved: {'Yes' if lead.pre_approved else 'No'}\n"
        f"Has agent: {'Yes' if lead.has_agent else 'No'}"
    )
    if lead.notes:
        text += f"\nNotes: {lead.notes}"
    await send_telegram(TELEGRAM_CHAT_ID, text)


def format_lead_detail(lead_id: int) -> str:
    if lead_id not in leads_db:
        return f"Lead #{lead_id} not found."
    r = leads_db[lead_id]
    lead = r["lead"]
    classification = r["classification"]
    emoji = CLASSIFICATION_EMOJI[classification]
    budget_fmt = f"${lead['budget']:,}" if lead.get("budget") else "Not specified"
    return (
        f"<b>Lead #{lead_id}</b>\n\n"
        f"Name: {lead['name']}\n"
        f"Email: {lead['email']}\n"
        f"Phone: {lead['phone']}\n"
        f"Status: {emoji} <b>{classification}</b>\n"
        f"Budget: {budget_fmt}\n"
        f"Timeline: {lead['timeline_months']} month(s)\n"
        f"Pre-approved: {'Yes' if lead.get('pre_approved') else 'No'}\n"
        f"Has agent: {'Yes' if lead.get('has_agent') else 'No'}"
        + (f"\nNotes: {lead['notes']}" if lead.get("notes") else "")
    )


@app.post("/webhook/new-lead")
async def new_lead(lead: Lead):
    global lead_counter
    lead_counter += 1
    lead_id = lead_counter

    classification = classify_lead(lead)
    leads_db[lead_id] = {"lead": lead.model_dump(), "classification": classification}

    try:
        send_email(lead.email, lead.name, classification)
    except Exception as e:
        print(f"Email error: {e}")
    try:
        send_sms(lead.phone, lead.name, classification)
    except Exception as e:
        print(f"SMS error: {e}")
    try:
        await notify_telegram_new_lead(lead_id, lead, classification)
    except Exception as e:
        print(f"Telegram error: {e}")

    return {
        "status": "success",
        "lead_id": lead_id,
        "lead": lead.name,
        "classification": classification,
        "message": f"Lead classified as {classification}. Notifications sent.",
    }


@app.post("/webhook/telegram")
async def telegram_webhook(request: Request):
    data = await request.json()
    message = data.get("message") or data.get("edited_message")
    if not message:
        return {"ok": True}

    chat_id = message["chat"]["id"]
    # Strip bot username suffix so commands work in groups (/health@botname → /health)
    raw = message.get("text", "").strip()
    text = raw.split("@")[0] if raw.startswith("/") else raw

    if text == "/health":
        reply = (
            f"<b>System Status</b>\n\n"
            f"Status: OK\n"
            f"Leads processed: {lead_counter}"
        )
        await send_telegram(chat_id, reply)

    elif text.startswith("/lead"):
        parts = text.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].lstrip("#").isdigit():
            await send_telegram(chat_id, "Usage: /lead <id>  e.g. /lead 3")
        else:
            lead_id = int(parts[1].lstrip("#"))
            await send_telegram(chat_id, format_lead_detail(lead_id))

    return {"ok": True}


@app.get("/")
async def root():
    return {"message": "Buyer Readiness Triage System is running!"}
