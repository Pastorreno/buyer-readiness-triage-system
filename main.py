import os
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


@app.post("/webhook/new-lead")
async def new_lead(lead: Lead):
    classification = classify_lead(lead)
    try:
        send_email(lead.email, lead.name, classification)
    except Exception as e:
        print(f"Email error: {e}")
    try:
        send_sms(lead.phone, lead.name, classification)
    except Exception as e:
        print(f"SMS error: {e}")
    return {"status": "success", "lead": lead.name,
            "classification": classification,
            "message": f"Lead classified as {classification}. Notifications sent."}


@app.get("/")
async def root():
    return {"message": "Buyer Readiness Triage System is running!"}
