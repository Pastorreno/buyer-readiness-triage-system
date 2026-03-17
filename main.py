import os
import httpx
from fastapi import FastAPI, Request, Depends, HTTPException
from fastapi.templating import Jinja2Templates
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from typing import Optional
from datetime import datetime
import sendgrid
from sendgrid.helpers.mail import Mail
from twilio.rest import Client
from sqlalchemy import create_engine, Column, Integer, String, Boolean, DateTime, ForeignKey, func
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker, Session, relationship

# ── Database ──────────────────────────────────────────────────────────────────
DATABASE_URL = "sqlite:///./leads.db"
engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


class AgentDB(Base):
    __tablename__ = "agents"
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False)
    email = Column(String, nullable=False)
    phone = Column(String, nullable=False)
    active = Column(Boolean, default=True)
    leads = relationship("LeadDB", back_populates="agent")


class LeadDB(Base):
    __tablename__ = "leads"
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String)
    email = Column(String)
    phone = Column(String)
    pre_approved = Column(Boolean, default=False)
    timeline_months = Column(Integer, default=12)
    has_agent = Column(Boolean, default=False)
    budget = Column(Integer, default=0)
    notes = Column(String, default="")
    classification = Column(String)
    score = Column(Integer)
    agent_id = Column(Integer, ForeignKey("agents.id"), nullable=True)
    agent = relationship("AgentDB", back_populates="leads")
    created_at = Column(DateTime, default=datetime.utcnow)


Base.metadata.create_all(bind=engine)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# ── App ───────────────────────────────────────────────────────────────────────
app = FastAPI(title="Buyer Readiness Triage System")
templates = Jinja2Templates(directory="templates")

# ── Environment Variables ─────────────────────────────────────────────────────
SENDGRID_API_KEY = os.getenv("SENDGRID_API_KEY")
TWILIO_ACCOUNT_SID = os.getenv("TWILIO_ACCOUNT_SID")
TWILIO_AUTH_TOKEN = os.getenv("TWILIO_AUTH_TOKEN")
TWILIO_PHONE_NUMBER = os.getenv("TWILIO_PHONE_NUMBER")
FROM_EMAIL = os.getenv("FROM_EMAIL")
MAKE_WEBHOOK_URL = os.getenv("MAKE_WEBHOOK_URL")  # Optional: forward events to Make.com


# ── Schemas ───────────────────────────────────────────────────────────────────
class Lead(BaseModel):
    name: str
    email: str
    phone: str
    pre_approved: Optional[bool] = False
    timeline_months: Optional[int] = 12
    has_agent: Optional[bool] = False
    budget: Optional[int] = 0
    notes: Optional[str] = ""


class AgentCreate(BaseModel):
    name: str
    email: str
    phone: str


# ── Classification ────────────────────────────────────────────────────────────
def classify_lead(lead: Lead) -> tuple:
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
        return "GREEN", score
    elif score >= 3:
        return "YELLOW", score
    else:
        return "RED", score


# ── Notifications ─────────────────────────────────────────────────────────────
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


def notify_agent_of_assignment(agent: AgentDB, lead: LeadDB):
    if SENDGRID_API_KEY and FROM_EMAIL:
        try:
            sg = sendgrid.SendGridAPIClient(api_key=SENDGRID_API_KEY)
            body = (f"Hi {agent.name},\n\n"
                    f"A new GREEN lead has been assigned to you:\n"
                    f"Name: {lead.name}\n"
                    f"Email: {lead.email}\n"
                    f"Phone: {lead.phone}\n"
                    f"Budget: ${lead.budget:,}\n"
                    f"Timeline: {lead.timeline_months} months\n\n"
                    f"Follow up as soon as possible!")
            message = Mail(from_email=FROM_EMAIL, to_emails=agent.email,
                           subject=f"New GREEN Lead Assigned: {lead.name}",
                           plain_text_content=body)
            sg.send(message)
        except Exception as e:
            print(f"Agent email error: {e}")

    if TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN:
        try:
            client = Client(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)
            client.messages.create(
                body=f"New GREEN lead: {lead.name} ({lead.phone}) | ${lead.budget:,} budget | {lead.timeline_months}mo timeline.",
                from_=TWILIO_PHONE_NUMBER,
                to=agent.phone
            )
        except Exception as e:
            print(f"Agent SMS error: {e}")


# ── Agent Assignment ──────────────────────────────────────────────────────────
def assign_agent(db: Session, lead: LeadDB) -> Optional[AgentDB]:
    """Assign the least-loaded active agent to a GREEN lead (round-robin by load)."""
    agents = db.query(AgentDB).filter(AgentDB.active == True).all()
    if not agents:
        return None
    agent = min(agents, key=lambda a: len(a.leads))
    lead.agent_id = agent.id
    db.commit()
    db.refresh(lead)
    notify_agent_of_assignment(agent, lead)
    return agent


# ── Make.com Forwarding ───────────────────────────────────────────────────────
async def forward_to_make(payload: dict):
    if not MAKE_WEBHOOK_URL:
        return
    try:
        async with httpx.AsyncClient() as client:
            await client.post(MAKE_WEBHOOK_URL, json=payload, timeout=10)
    except Exception as e:
        print(f"Make.com forward error: {e}")


# ── Routes ────────────────────────────────────────────────────────────────────
@app.post("/webhook/new-lead")
async def new_lead(lead: Lead, db: Session = Depends(get_db)):
    classification, score = classify_lead(lead)

    db_lead = LeadDB(
        name=lead.name, email=lead.email, phone=lead.phone,
        pre_approved=lead.pre_approved, timeline_months=lead.timeline_months,
        has_agent=lead.has_agent, budget=lead.budget, notes=lead.notes,
        classification=classification, score=score
    )
    db.add(db_lead)
    db.commit()
    db.refresh(db_lead)

    try:
        send_email(lead.email, lead.name, classification)
    except Exception as e:
        print(f"Email error: {e}")
    try:
        send_sms(lead.phone, lead.name, classification)
    except Exception as e:
        print(f"SMS error: {e}")

    assigned_agent = None
    if classification == "GREEN":
        assigned_agent = assign_agent(db, db_lead)

    await forward_to_make({
        "event": "new_lead",
        "lead_id": db_lead.id,
        "name": lead.name,
        "email": lead.email,
        "phone": lead.phone,
        "classification": classification,
        "score": score,
        "assigned_agent": assigned_agent.name if assigned_agent else None
    })

    return {
        "status": "success",
        "lead_id": db_lead.id,
        "lead": lead.name,
        "classification": classification,
        "score": score,
        "assigned_agent": assigned_agent.name if assigned_agent else None,
        "message": f"Lead classified as {classification}. Notifications sent."
    }


@app.post("/webhook/make")
async def make_webhook(request: Request, db: Session = Depends(get_db)):
    """
    Flexible endpoint for Make.com webhooks.
    Accepts any JSON payload and maps common field name variations to the Lead model.
    """
    data = await request.json()

    name = (data.get("name") or
            f"{data.get('first_name', '')} {data.get('last_name', '')}".strip() or
            "Unknown")
    email = data.get("email") or data.get("email_address", "")
    phone = data.get("phone") or data.get("mobile") or data.get("phone_number", "")

    lead = Lead(
        name=name,
        email=email,
        phone=phone,
        pre_approved=bool(data.get("pre_approved") or data.get("preApproved") or False),
        timeline_months=int(data.get("timeline_months") or data.get("timeline") or 12),
        has_agent=bool(data.get("has_agent") or data.get("hasAgent") or False),
        budget=int(data.get("budget") or 0),
        notes=data.get("notes") or data.get("message") or ""
    )

    return await new_lead(lead, db)


@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard(request: Request, filter: Optional[str] = None, db: Session = Depends(get_db)):
    query = db.query(LeadDB)
    if filter in ("RED", "YELLOW", "GREEN"):
        query = query.filter(LeadDB.classification == filter)
    leads = query.order_by(LeadDB.created_at.desc()).all()

    total = db.query(func.count(LeadDB.id)).scalar()
    green_count = db.query(func.count(LeadDB.id)).filter(LeadDB.classification == "GREEN").scalar()
    yellow_count = db.query(func.count(LeadDB.id)).filter(LeadDB.classification == "YELLOW").scalar()
    red_count = db.query(func.count(LeadDB.id)).filter(LeadDB.classification == "RED").scalar()

    return templates.TemplateResponse("dashboard.html", {
        "request": request,
        "leads": leads,
        "total": total,
        "green_count": green_count,
        "yellow_count": yellow_count,
        "red_count": red_count,
        "active_filter": filter
    })


@app.get("/leads")
async def list_leads(classification: Optional[str] = None, db: Session = Depends(get_db)):
    query = db.query(LeadDB)
    if classification:
        query = query.filter(LeadDB.classification == classification.upper())
    leads = query.order_by(LeadDB.created_at.desc()).all()
    return [
        {
            "id": l.id, "name": l.name, "email": l.email, "phone": l.phone,
            "budget": l.budget, "timeline_months": l.timeline_months,
            "pre_approved": l.pre_approved, "classification": l.classification,
            "score": l.score, "agent": l.agent.name if l.agent else None,
            "created_at": l.created_at.isoformat()
        } for l in leads
    ]


@app.post("/agents", status_code=201)
async def create_agent(agent: AgentCreate, db: Session = Depends(get_db)):
    db_agent = AgentDB(name=agent.name, email=agent.email, phone=agent.phone)
    db.add(db_agent)
    db.commit()
    db.refresh(db_agent)
    return {"id": db_agent.id, "name": db_agent.name, "email": db_agent.email,
            "phone": db_agent.phone, "active": db_agent.active, "lead_count": 0}


@app.get("/agents")
async def list_agents(db: Session = Depends(get_db)):
    agents = db.query(AgentDB).all()
    return [{"id": a.id, "name": a.name, "email": a.email, "phone": a.phone,
             "active": a.active, "lead_count": len(a.leads)} for a in agents]


@app.put("/agents/{agent_id}/toggle")
async def toggle_agent(agent_id: int, db: Session = Depends(get_db)):
    agent = db.query(AgentDB).filter(AgentDB.id == agent_id).first()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    agent.active = not agent.active
    db.commit()
    return {"id": agent.id, "name": agent.name, "active": agent.active}


@app.put("/leads/{lead_id}/assign/{agent_id}")
async def assign_lead_manually(lead_id: int, agent_id: int, db: Session = Depends(get_db)):
    lead = db.query(LeadDB).filter(LeadDB.id == lead_id).first()
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    agent = db.query(AgentDB).filter(AgentDB.id == agent_id).first()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    lead.agent_id = agent_id
    db.commit()
    return {"lead_id": lead_id, "assigned_agent": agent.name}


@app.get("/")
async def root():
    return {
        "message": "Buyer Readiness Triage System is running!",
        "endpoints": {
            "inbound_lead": "POST /webhook/new-lead",
            "make_com_webhook": "POST /webhook/make",
            "dashboard": "GET /dashboard",
            "leads_api": "GET /leads?classification=GREEN|YELLOW|RED",
            "agents_api": "GET|POST /agents",
            "assign_lead": "PUT /leads/{id}/assign/{agent_id}",
            "toggle_agent": "PUT /agents/{id}/toggle"
        }
    }
