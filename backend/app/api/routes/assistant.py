"""The Hatua assistant for caregivers (app/services/assistant.py has the safety design).

    GET    /assistant   the caregiver's saved conversation, and whether the assistant is on
    POST   /assistant   ask; optional child_id (that child's age and latest check summary go
                        to the AI, never names)
    DELETE /assistant   clear the saved conversation
"""
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.api.deps import get_child, require
from app.core.config import settings
from app.db.models import AssistantMessage, CaregiverInput, Child, PredictionResult, User
from app.db.session import get_db
from app.services import assistant
from app.services.results import age_in_months

router = APIRouter()
caregiver_only = require("caregiver")


class AssistantIn(BaseModel):
    body: str = Field(min_length=1, max_length=1000)
    child_id: uuid.UUID | None = None


def _latest_check(db: Session, child: Child) -> str | None:
    """Summary of the child's latest check for the assistant, or None if there is none."""
    row = db.execute(select(CaregiverInput, PredictionResult)
                     .join(PredictionResult, PredictionResult.input_id == CaregiverInput.input_id)
                     .where(CaregiverInput.child_id == child.child_id)
                     .order_by(CaregiverInput.submitted_at.desc()).limit(1)).first()
    if row is None:
        return None
    inp, pred = row
    days = max((datetime.now(timezone.utc) - inp.submitted_at).days, 0)
    return assistant.check_summary(inp.responses, pred.shap_values.get("explanation", {}),
                                   inp.age_months, days)


def _used_today(db: Session, user: User) -> int:
    return db.scalar(select(func.count()).select_from(AssistantMessage).where(
        AssistantMessage.caregiver_id == user.user_id, AssistantMessage.role == "user",
        AssistantMessage.created_at >= assistant.day_start())) or 0


def _state(db: Session, user: User) -> dict:
    rows = db.scalars(select(AssistantMessage)
                      .where(AssistantMessage.caregiver_id == user.user_id)
                      .order_by(AssistantMessage.created_at, AssistantMessage.role.desc())).all()
    # The daily limit is enforced but not shown, so it does not read as a quota to use up.
    return {
        "available": bool(settings.openai_api_key),
        "messages": [{"message_id": m.message_id, "role": m.role, "body": m.body,
                      "flagged": m.flagged, "child_id": m.child_id,
                      "created_at": m.created_at} for m in rows],
    }


@router.get("")
def conversation(user: User = Depends(caregiver_only), db: Session = Depends(get_db)):
    return _state(db, user)


@router.post("")
def ask(body: AssistantIn, user: User = Depends(caregiver_only), db: Session = Depends(get_db)):
    question = body.body.strip()
    if not question:
        raise HTTPException(422, "write a message first")
    child = get_child(body.child_id, user, db) if body.child_id else None
    if _used_today(db, user) >= settings.assistant_daily_limit:
        raise HTTPException(429, "you have reached today's limit for the assistant; try "
                                 "again tomorrow, or message your health worker")
    child_age = age_in_months(child.date_of_birth) if child else None
    flagged = assistant.needs_urgent_reply(question, child_age)
    if flagged:
        # Fixed reply, no AI: works even when the assistant is switched off. In the
        # language the message is written in, so a Swahili question gets Swahili.
        reply = assistant.urgent_reply(assistant.message_language(question, user.language))
    else:
        history = [(m.role, m.body) for m in db.scalars(
            select(AssistantMessage).where(AssistantMessage.caregiver_id == user.user_id)
            .order_by(AssistantMessage.created_at.desc(), AssistantMessage.role)
            .limit(assistant.HISTORY)).all()][::-1]
        age = age_in_months(child.date_of_birth) if child else None
        try:
            # The names on the account (the caregiver's and their children's) are
            # replaced before anything is sent, even when the caregiver types them.
            names = [user.full_name, *db.scalars(select(Child.first_name)
                                                 .where(Child.caregiver_id == user.user_id))]
            check = _latest_check(db, child) if child else None
            reply = assistant.ask(history, question, user.language, age, names, check)
        except assistant.AssistantOff:
            raise HTTPException(503, "the assistant is not switched on yet")
        except assistant.AssistantFailed:
            raise HTTPException(502, "the assistant could not answer just now; please try again")
    child_id = child.child_id if child else None
    # Both rows get the same timestamp (one transaction); the queries above order a
    # question before its answer by role.
    db.add(AssistantMessage(caregiver_id=user.user_id, child_id=child_id, role="user",
                            body=question))
    db.add(AssistantMessage(caregiver_id=user.user_id, child_id=child_id, role="assistant",
                            body=reply, flagged=flagged))
    db.commit()
    return _state(db, user)


@router.delete("", status_code=204)
def clear(user: User = Depends(caregiver_only), db: Session = Depends(get_db)):
    db.execute(delete(AssistantMessage).where(AssistantMessage.caregiver_id == user.user_id))
    db.commit()
