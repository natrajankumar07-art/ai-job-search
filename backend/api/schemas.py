"""Request bodies. Unknown fields are rejected (extra="forbid")."""

from __future__ import annotations

import json
import uuid
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

URL = r"^https?://[^\s]{1,2000}$"
MEDIA_TYPES = Literal["application/pdf", "text/plain", "text/markdown", "application/x-tex",
                      "application/vnd.openxmlformats-officedocument.wordprocessingml.document"]
APPLICATION_STATUS = Literal["drafted", "applied", "interview", "offer", "hired", "rejected", "no_response",
                             "offer_declined", "withdrawn"]
MAX_PROFILE_BYTES = 100_000


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Register(Body):
    email: str = Field(min_length=6, max_length=320, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    display_name: str = Field(min_length=1, max_length=200)
    password: str = Field(min_length=12, max_length=1024)


class Login(Body):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=1024)


class Activate(Body):
    token: str = Field(min_length=32, max_length=200)


class AgentRun(Body):
    goal: str = Field(default="", max_length=1000)
    q: str = Field(default="", max_length=80)
    location: str = Field(default="", max_length=80)
    employment_type: str = Field(default="", max_length=80)


class AgentDecision(Body):
    job_id: str = Field(pattern=r"^j[0-9]{2}$")
    decision: Literal["approved", "declined"]


class RoleUpdate(Body):
    role: Literal["candidate", "recruiter", "organization_admin"]


class AccountStatusUpdate(Body):
    status: Literal["active", "disabled"]


def _profile_data(value: dict) -> dict:
    if len(json.dumps(value, ensure_ascii=False).encode("utf-8")) > MAX_PROFILE_BYTES:
        raise ValueError(f"profile data must be at most {MAX_PROFILE_BYTES} bytes")
    return value


class ProfileCreate(Body):
    display_name: str = Field(min_length=1, max_length=200)
    data: dict
    is_synthetic: bool = False

    @field_validator("data")
    @classmethod
    def _data(cls, v):
        return _profile_data(v)


class ProfileUpdate(Body):
    display_name: Optional[str] = Field(default=None, min_length=1, max_length=200)
    data: Optional[dict] = None

    @field_validator("data")
    @classmethod
    def _data(cls, v):
        return None if v is None else _profile_data(v)


class ResumeCreate(Body):
    filename: str = Field(min_length=1, max_length=255, pattern=r"^[^/\\\x00]+$")
    media_type: MEDIA_TYPES
    byte_size: int = Field(gt=0, le=10 * 1024 * 1024)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class SourceCreate(Body):
    kind: Literal["manual", "portal", "feed", "email"]
    name: str = Field(min_length=1, max_length=200)
    base_url: Optional[str] = Field(default=None, pattern=URL)


class PostingCreate(Body):
    title: str = Field(min_length=1, max_length=300)
    company: str = Field(min_length=1, max_length=300)
    location: Optional[str] = Field(default=None, max_length=300)
    url: Optional[str] = Field(default=None, pattern=URL)
    source_id: Optional[uuid.UUID] = None
    text: str = Field(min_length=1, max_length=200_000)


class EvaluationCreate(Body):
    profile_id: uuid.UUID
    posting_id: uuid.UUID
    allow_flagged: bool = False  # set only after a person has read the posting_guard findings
    budget_usd: float = Field(default=1.0, gt=0, le=5)


class ApplicationCreate(Body):
    profile_id: uuid.UUID
    posting_id: uuid.UUID
    status: APPLICATION_STATUS = "drafted"


class ApplicationEventCreate(Body):
    event_type: Literal["status_change", "note"]
    to_status: Optional[APPLICATION_STATUS] = None
    note: Optional[str] = Field(default=None, max_length=2000)


class UsageReconcile(Body):
    actual_usd: float = Field(ge=0, le=1000)
