"""AI chatbot router for the Property Dealer module.

Provides:
- POST /api/dealer/chat  (tool-calling assistant scoped to the logged-in dealer)
- POST /api/dealer/stt   (Whisper audio transcription fallback for voice input)

Safety model:
- Every tool call is scoped to the logged-in dealer's user id. No tool ever
  accepts a dealer_id argument from the model.
- READ tools execute immediately.
- WRITE tools are validated and returned as a signed `pending_action`.
  They only run after the user confirms, by sending the `confirmation_token`
  back to POST /api/dealer/chat. Tokens are tied to the dealer and expire.
"""

import json
import logging
import os
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta
from typing import Any

import httpx
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from jose import JWTError, jwt
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.orm import Session

from ..auth import require_role
from ..config import ALGORITHM, SECRET_KEY
from ..database import get_db
from ..models import ROLE_DEALER, User
from ..schemas import (
    AgreementCreate,
    CommissionCreate,
    DealerProfileCreate,
    DealerProfileUpdate,
    InquiryCreate,
    InquiryUpdate,
    LinkInviteByEmail,
    LinkRequest,
    ListingCreate,
    ListingUpdate,
)
from . import dealers as dealer_routes

logger = logging.getLogger("rent_aasan.dealer_chat")

router = APIRouter(prefix="/api/dealer", tags=["dealer-chat"])
dealer_only = require_role(ROLE_DEALER)


# ---------------------------------------------------------------- config
def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


LLM_PROVIDER = os.environ.get("LLM_PROVIDER", "anthropic").lower()
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
ANTHROPIC_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-3-5-sonnet-20241022")
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
OPENAI_BASE_URL = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
STT_API_KEY = os.environ.get("STT_API_KEY", "") or OPENAI_API_KEY
STT_BASE_URL = os.environ.get("STT_BASE_URL", OPENAI_BASE_URL).rstrip("/")
STT_MODEL = os.environ.get("STT_MODEL", "whisper-1")
CHAT_MAX_TOKENS = _env_int("CHAT_MAX_TOKENS", 1024)
CHAT_HISTORY_LIMIT = _env_int("CHAT_HISTORY_LIMIT", 10)
CHAT_RATE_LIMIT_PER_MIN = _env_int("CHAT_RATE_LIMIT_PER_MIN", 20)
CHAT_TOKEN_CAP_PER_REQUEST = _env_int("CHAT_TOKEN_CAP_PER_REQUEST", 12000)
CHAT_CONFIRM_TTL_SECONDS = _env_int("CHAT_CONFIRM_TTL_SECONDS", 300)
MAX_TOOL_ROUNDS = 4

SYSTEM_PROMPT = """You are the AI assistant for a Property Dealer in RentAasan (Rental Property Management System).

Rules:
- You can only access the logged-in dealer's own data through the provided tools.
- You have READ tools that run immediately, and WRITE tools that only propose an action.
  A write tool does NOT change data: the system returns status "pending_confirmation" and
  the dealer must press Confirm in the UI before it runs.
- Never invent features or data. If the dealer asks for tenants, rent payments, complaints,
  reminders, or any write action (create/update/delete), honestly explain that those are not available in this assistant yet and guide them to the relevant screen if applicable.
- Reply in the SAME language the user used: English, Urdu (اردو), or Roman Urdu/Hinglish.
- Keep answers concise, accurate, and easy to scan. Currency is AFN.
- Do not ask for or accept a dealer_id — all tool calls are automatically scoped to the logged-in dealer.
- After a write tool returns pending_confirmation, tell the dealer to press Confirm to execute it."""


# ---------------------------------------------------------------- rate limit
_rate_buckets: dict[int, deque[float]] = defaultdict(deque)


def _check_rate_limit(dealer_id: int) -> None:
    now = time.monotonic()
    bucket = _rate_buckets[dealer_id]
    cutoff = now - 60.0
    while bucket and bucket[0] < cutoff:
        bucket.popleft()
    if len(bucket) >= CHAT_RATE_LIMIT_PER_MIN:
        raise HTTPException(
            status_code=429,
            detail=f"Rate limit exceeded ({CHAT_RATE_LIMIT_PER_MIN} requests/minute). Please wait.",
        )
    bucket.append(now)


# ---------------------------------------------------------------- schemas
class ChatMessage(BaseModel):
    role: str = Field(..., pattern="^(user|assistant)$")
    content: str = Field(..., min_length=1, max_length=4000)


class ChatRequest(BaseModel):
    message: str | None = Field(default=None, max_length=2000)
    history: list[ChatMessage] = Field(default_factory=list)
    confirmation_token: str | None = Field(default=None, max_length=2000)


class ToolResultOut(BaseModel):
    tool: str
    data: Any


class PendingActionOut(BaseModel):
    tool: str
    args: dict[str, Any]
    description: str
    confirmation_token: str


class ChatResponse(BaseModel):
    reply: str
    tool_results: list[ToolResultOut] = Field(default_factory=list)
    pending_action: PendingActionOut | None = None
    provider: str


# ---------------------------------------------------------------- tool definitions
READ_TOOL_DEFS = [
    {
        "name": "get_dealer_profile",
        "description": "Get the logged-in dealer's business profile (business_name, phone, areas_served).",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "list_linked_landlords",
        "description": "List all landlord-dealer links (active, pending, revoked) for the logged-in dealer.",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "list_properties",
        "description": "List all properties covered by active links for the logged-in dealer.",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "get_property",
        "description": "Get details of a single linked property by property_id.",
        "input_schema": {
            "type": "object",
            "properties": {"property_id": {"type": "integer", "minimum": 1}},
            "required": ["property_id"],
        },
    },
    {
        "name": "list_listings",
        "description": "List all property listings created by the logged-in dealer.",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "list_inquiries",
        "description": "List all prospective tenant inquiries/leads for the logged-in dealer.",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "list_commissions",
        "description": "List all commission records for the logged-in dealer.",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "get_dashboard_summary",
        "description": "Get dashboard summary counts: linked landlords, properties, vacant count, open inquiries, pending commission total, recent inquiries, and recent listings.",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "list_agreements",
        "description": "List all rental agreements drafted by the logged-in dealer.",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "get_agreement",
        "description": "Get details of a single rental agreement by agreement_id.",
        "input_schema": {
            "type": "object",
            "properties": {"agreement_id": {"type": "integer", "minimum": 1}},
            "required": ["agreement_id"],
        },
    },
]

# Write tools only PROPOSE an action. They run after an explicit user confirmation.
WRITE_TOOL_DEFS = [
    {
        "name": "create_profile",
        "description": "PROPOSE creating the dealer business profile (requires confirmation).",
        "input_schema": {
            "type": "object",
            "properties": {
                "business_name": {"type": "string", "minLength": 1, "maxLength": 200},
                "phone": {"type": "string", "maxLength": 40},
                "areas_served": {"type": "string"},
            },
            "required": ["business_name"],
        },
    },
    {
        "name": "update_profile",
        "description": "PROPOSE updating the dealer business profile (requires confirmation).",
        "input_schema": {
            "type": "object",
            "properties": {
                "business_name": {"type": "string", "minLength": 1, "maxLength": 200},
                "phone": {"type": "string", "maxLength": 40},
                "areas_served": {"type": "string"},
            },
            "required": [],
        },
    },
    {
        "name": "invite_landlord",
        "description": "PROPOSE inviting a registered landlord by email to link with the dealer, optionally for one property_id (requires confirmation).",
        "input_schema": {
            "type": "object",
            "properties": {
                "email": {"type": "string"},
                "property_id": {"type": "integer", "minimum": 1},
            },
            "required": ["email"],
        },
    },
    {
        "name": "request_link",
        "description": "PROPOSE requesting a link to a landlord by landlord_id, optionally for one property_id (requires confirmation).",
        "input_schema": {
            "type": "object",
            "properties": {
                "landlord_id": {"type": "integer", "minimum": 1},
                "property_id": {"type": "integer", "minimum": 1},
            },
            "required": ["landlord_id"],
        },
    },
    {
        "name": "accept_link",
        "description": "PROPOSE accepting a pending landlord link by link_id (requires confirmation).",
        "input_schema": {
            "type": "object",
            "properties": {"link_id": {"type": "integer", "minimum": 1}},
            "required": ["link_id"],
        },
    },
    {
        "name": "reject_link",
        "description": "PROPOSE rejecting a pending landlord link by link_id (requires confirmation).",
        "input_schema": {
            "type": "object",
            "properties": {"link_id": {"type": "integer", "minimum": 1}},
            "required": ["link_id"],
        },
    },
    {
        "name": "revoke_link",
        "description": "PROPOSE revoking an active landlord link by link_id (requires confirmation).",
        "input_schema": {
            "type": "object",
            "properties": {"link_id": {"type": "integer", "minimum": 1}},
            "required": ["link_id"],
        },
    },
    {
        "name": "create_listing",
        "description": "PROPOSE creating a property listing for a linked property (requires confirmation).",
        "input_schema": {
            "type": "object",
            "properties": {
                "property_id": {"type": "integer", "minimum": 1},
                "is_vacant": {"type": "boolean"},
                "listing_notes": {"type": "string"},
            },
            "required": ["property_id"],
        },
    },
    {
        "name": "update_listing",
        "description": "PROPOSE updating a listing's is_vacant flag or listing_notes (requires confirmation).",
        "input_schema": {
            "type": "object",
            "properties": {
                "listing_id": {"type": "integer", "minimum": 1},
                "is_vacant": {"type": "boolean"},
                "listing_notes": {"type": "string"},
            },
            "required": ["listing_id"],
        },
    },
    {
        "name": "delete_listing",
        "description": "PROPOSE deleting a listing by listing_id (requires confirmation).",
        "input_schema": {
            "type": "object",
            "properties": {"listing_id": {"type": "integer", "minimum": 1}},
            "required": ["listing_id"],
        },
    },
    {
        "name": "create_inquiry",
        "description": "PROPOSE logging a new prospective tenant inquiry on a linked property (requires confirmation).",
        "input_schema": {
            "type": "object",
            "properties": {
                "property_id": {"type": "integer", "minimum": 1},
                "prospective_tenant_name": {"type": "string", "minLength": 1},
                "contact_number": {"type": "string", "minLength": 1},
                "notes": {"type": "string"},
                "status": {
                    "type": "string",
                    "enum": ["new", "viewing_scheduled", "closed", "lost"],
                },
                "viewing_date": {"type": "string"},
            },
            "required": ["property_id", "prospective_tenant_name", "contact_number"],
        },
    },
    {
        "name": "update_inquiry",
        "description": "PROPOSE updating an inquiry's details or status by inquiry_id (requires confirmation).",
        "input_schema": {
            "type": "object",
            "properties": {
                "inquiry_id": {"type": "integer", "minimum": 1},
                "prospective_tenant_name": {"type": "string", "minLength": 1},
                "contact_number": {"type": "string", "minLength": 1},
                "notes": {"type": "string"},
                "status": {
                    "type": "string",
                    "enum": ["new", "viewing_scheduled", "closed", "lost"],
                },
                "viewing_date": {"type": "string"},
            },
            "required": ["inquiry_id"],
        },
    },
    {
        "name": "delete_inquiry",
        "description": "PROPOSE deleting an inquiry by inquiry_id (requires confirmation).",
        "input_schema": {
            "type": "object",
            "properties": {"inquiry_id": {"type": "integer", "minimum": 1}},
            "required": ["inquiry_id"],
        },
    },
    {
        "name": "create_commission",
        "description": "PROPOSE creating a commission record for a linked property (requires confirmation).",
        "input_schema": {
            "type": "object",
            "properties": {
                "property_id": {"type": "integer", "minimum": 1},
                "amount": {"type": "number", "exclusiveMinimum": 0},
                "deal_closed_date": {"type": "string"},
                "notes": {"type": "string"},
            },
            "required": ["property_id", "amount"],
        },
    },
    {
        "name": "create_agreement",
        "description": "PROPOSE creating a rental agreement draft, optionally linked to a property_id (requires confirmation).",
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "minLength": 1, "maxLength": 200},
                "content": {"type": "string"},
                "property_id": {"type": "integer", "minimum": 1},
            },
            "required": ["title", "content"],
        },
    },
    {
        "name": "delete_agreement",
        "description": "PROPOSE deleting a rental agreement by agreement_id (requires confirmation).",
        "input_schema": {
            "type": "object",
            "properties": {"agreement_id": {"type": "integer", "minimum": 1}},
            "required": ["agreement_id"],
        },
    },
]

TOOL_DEFS = READ_TOOL_DEFS + WRITE_TOOL_DEFS
READ_TOOL_NAMES = {t["name"] for t in READ_TOOL_DEFS}
WRITE_TOOL_NAMES = {t["name"] for t in WRITE_TOOL_DEFS}
ALLOWED_TOOLS = {t["name"] for t in TOOL_DEFS}

# Pydantic schema per write tool, used to validate arguments before staging/running.
_WRITE_SCHEMAS: dict[str, type[BaseModel]] = {
    "create_profile": DealerProfileCreate,
    "update_profile": DealerProfileUpdate,
    "invite_landlord": LinkInviteByEmail,
    "request_link": LinkRequest,
    "create_listing": ListingCreate,
    "update_listing": ListingUpdate,
    "create_inquiry": InquiryCreate,
    "update_inquiry": InquiryUpdate,
    "create_commission": CommissionCreate,
    "create_agreement": AgreementCreate,
}

_LINK_ACTIONS = {"accept_link", "reject_link", "revoke_link"}
_DELETE_ACTIONS = {"delete_listing", "delete_inquiry", "delete_agreement"}


# ---------------------------------------------------------------- helpers
def _to_jsonable(value: Any) -> Any:
    if value is None:
        return None
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, list):
        return [_to_jsonable(item) for item in value]
    if isinstance(value, dict):
        return {k: _to_jsonable(v) for k, v in value.items()}
    return value


def _require_int_arg(args: dict[str, Any], key: str) -> int:
    val = args.get(key)
    if isinstance(val, bool) or not isinstance(val, int) or val < 1:
        raise ValueError(f"Invalid argument '{key}': must be a positive integer")
    return val


def _validate_write_args(name: str, raw_args: dict[str, Any]) -> dict[str, Any]:
    """Validate write-tool arguments against the existing request schemas."""
    if not isinstance(raw_args, dict):
        raise ValueError("Tool arguments must be an object")

    if name in _LINK_ACTIONS or name in _DELETE_ACTIONS:
        key = "link_id" if name in _LINK_ACTIONS else name.replace("delete_", "") + "_id"
        return {key: _require_int_arg(raw_args, key)}

    schema = _WRITE_SCHEMAS[name]
    allowed = set(schema.model_fields.keys())
    raw = dict(raw_args)
    id_key = {"update_listing": "listing_id", "update_inquiry": "inquiry_id"}.get(name)
    ident = None
    if id_key:
        if id_key not in raw:
            raise ValueError(f"Missing argument '{id_key}'")
        ident = _require_int_arg(raw, id_key)
        raw.pop(id_key)
    unknown = set(raw.keys()) - allowed
    if unknown:
        raise ValueError(f"Unknown argument(s): {', '.join(sorted(unknown))}")
    try:
        parsed = schema.model_validate(raw)
    except ValidationError as exc:
        first = exc.errors()[0]
        field = first.get("loc", ("?",))[-1]
        raise ValueError(f"Invalid argument '{field}': {first.get('msg')}")

    data = parsed.model_dump(exclude_unset=True)
    if "status" in data and data["status"] not in {
        "new",
        "viewing_scheduled",
        "closed",
        "lost",
    }:
        raise ValueError(
            "Invalid argument 'status': must be new, viewing_scheduled, closed, or lost"
        )
    if name == "update_profile" and not data:
        raise ValueError("At least one profile field is required")
    if id_key:
        if not data:
            raise ValueError("At least one field to update is required")
        data = {id_key: ident, **data}
    return data


def _describe_write(name: str, args: dict[str, Any]) -> str:
    if "email" in args:
        return f"{name}: {args['email']}"
    if "title" in args:
        return f"{name}: {args['title']}"
    short = {k: v for k, v in args.items() if not isinstance(v, (dict, list))}
    return f"{name}: {json.dumps(short, ensure_ascii=False, default=str)[:300]}"


def make_confirm_token(user_id: int, tool: str, args: dict[str, Any]) -> str:
    payload = {
        "purpose": "dealer_chat_confirm",
        "sub": str(user_id),
        "tool": tool,
        "args": args,
        "exp": datetime.utcnow() + timedelta(seconds=CHAT_CONFIRM_TTL_SECONDS),
    }
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)


def verify_confirm_token(token: str, user_id: int) -> tuple[str, dict[str, Any]]:
    """Return (tool, args) only when the token belongs to this dealer and is unexpired."""
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except JWTError:
        raise ValueError("Invalid or expired confirmation token")
    if payload.get("purpose") != "dealer_chat_confirm":
        raise ValueError("Invalid confirmation token")
    if payload.get("sub") != str(user_id):
        raise ValueError("Confirmation token does not belong to this dealer")
    tool = payload.get("tool")
    if tool not in WRITE_TOOL_NAMES:
        raise ValueError("Token does not reference a write action")
    args = payload.get("args")
    if not isinstance(args, dict):
        raise ValueError("Invalid confirmation payload")
    return tool, args


# ---------------------------------------------------------------- tool execution
def execute_dealer_tool(name: str, args: dict[str, Any], user: User, db: Session) -> Any:
    """Execute a read-only dealer tool strictly scoped to `user`.

    Write tools are rejected here; they must go through the confirmation flow
    (`stage_dealer_tool` -> `execute_confirmed_write`).
    """
    if name in WRITE_TOOL_NAMES:
        raise ValueError(f"Write tool '{name}' requires explicit user confirmation")
    if name not in READ_TOOL_NAMES:
        raise ValueError(f"Unknown or disallowed tool: {name}")
    if not isinstance(args, dict):
        raise ValueError("Tool arguments must be an object")

    arg_keys = sorted(args.keys())
    try:
        if name == "get_dealer_profile":
            res = dealer_routes.get_profile(user=user, db=db)
        elif name == "list_linked_landlords":
            res = dealer_routes.my_landlords(user=user, db=db)
        elif name == "list_properties":
            res = dealer_routes.dealer_properties(user=user, db=db)
        elif name == "get_property":
            pid = _require_int_arg(args, "property_id")
            res = dealer_routes.dealer_property(property_id=pid, user=user, db=db)
        elif name == "list_listings":
            res = dealer_routes.list_listings(user=user, db=db)
        elif name == "list_inquiries":
            res = dealer_routes.list_inquiries(user=user, db=db)
        elif name == "list_commissions":
            res = dealer_routes.list_commissions(user=user, db=db)
        elif name == "get_dashboard_summary":
            res = dealer_routes.dashboard_summary(user=user, db=db)
        elif name == "list_agreements":
            res = dealer_routes.list_agreements(user=user, db=db)
        elif name == "get_agreement":
            aid = _require_int_arg(args, "agreement_id")
            res = dealer_routes.get_agreement(agreement_id=aid, user=user, db=db)
        else:
            raise ValueError(f"Unhandled tool: {name}")

        logger.info("dealer_chat tool=%s dealer_id=%s args=%s status=ok", name, user.id, arg_keys)
        return _to_jsonable(res)
    except HTTPException as exc:
        logger.warning(
            "dealer_chat tool=%s dealer_id=%s args=%s status=http_%s",
            name,
            user.id,
            arg_keys,
            exc.status_code,
        )
        return {"error": exc.detail, "status_code": exc.status_code}
    except ValueError as exc:
        logger.warning("dealer_chat tool=%s dealer_id=%s args=%s status=bad_args", name, user.id, arg_keys)
        return {"error": str(exc), "status_code": 400}


def execute_confirmed_write(name: str, args: dict[str, Any], user: User, db: Session) -> Any:
    """Run a validated write tool, strictly scoped to `user`."""
    if name not in WRITE_TOOL_NAMES:
        raise ValueError(f"Not a write tool: {name}")
    validated = _validate_write_args(name, args)
    arg_keys = sorted(validated.keys())
    try:
        if name == "create_profile":
            res = dealer_routes.create_profile(
                payload=DealerProfileCreate.model_validate(validated), user=user, db=db
            )
        elif name == "update_profile":
            res = dealer_routes.update_profile(
                payload=DealerProfileUpdate.model_validate(validated), user=user, db=db
            )
        elif name == "invite_landlord":
            res = dealer_routes.invite_landlord(
                payload=LinkInviteByEmail.model_validate(validated), user=user, db=db
            )
        elif name == "request_link":
            res = dealer_routes.request_link(
                payload=LinkRequest.model_validate(validated), user=user, db=db
            )
        elif name == "accept_link":
            res = dealer_routes.accept_link(link_id=validated["link_id"], user=user, db=db)
        elif name == "reject_link":
            res = dealer_routes.reject_link_route(link_id=validated["link_id"], user=user, db=db)
        elif name == "revoke_link":
            res = dealer_routes.revoke_link_route(link_id=validated["link_id"], user=user, db=db)
        elif name == "create_listing":
            res = dealer_routes.create_listing(
                payload=ListingCreate.model_validate(validated), user=user, db=db
            )
        elif name == "update_listing":
            ident = validated.pop("listing_id")
            res = dealer_routes.update_listing(
                listing_id=ident,
                payload=ListingUpdate.model_validate(validated),
                user=user,
                db=db,
            )
        elif name == "delete_listing":
            res = dealer_routes.delete_listing(listing_id=validated["listing_id"], user=user, db=db)
        elif name == "create_inquiry":
            res = dealer_routes.create_inquiry(
                payload=InquiryCreate.model_validate(validated), user=user, db=db
            )
        elif name == "update_inquiry":
            ident = validated.pop("inquiry_id")
            res = dealer_routes.update_inquiry(
                inquiry_id=ident,
                payload=InquiryUpdate.model_validate(validated),
                user=user,
                db=db,
            )
        elif name == "delete_inquiry":
            res = dealer_routes.delete_inquiry(inquiry_id=validated["inquiry_id"], user=user, db=db)
        elif name == "create_commission":
            res = dealer_routes.create_commission(
                payload=CommissionCreate.model_validate(validated), user=user, db=db
            )
        elif name == "create_agreement":
            res = dealer_routes.create_agreement(
                payload=AgreementCreate.model_validate(validated), user=user, db=db
            )
        elif name == "delete_agreement":
            res = dealer_routes.delete_agreement(
                agreement_id=validated["agreement_id"], user=user, db=db
            )
        else:
            raise ValueError(f"Unhandled write tool: {name}")

        logger.info("dealer_chat tool=%s dealer_id=%s args=%s status=confirmed_ok", name, user.id, arg_keys)
        return _to_jsonable(res)
    except HTTPException as exc:
        logger.warning(
            "dealer_chat tool=%s dealer_id=%s args=%s status=http_%s",
            name,
            user.id,
            arg_keys,
            exc.status_code,
        )
        return {"error": exc.detail, "status_code": exc.status_code}
    except ValueError as exc:
        logger.warning("dealer_chat tool=%s dealer_id=%s args=%s status=bad_args", name, user.id, arg_keys)
        return {"error": str(exc), "status_code": 400}


def stage_dealer_tool(
    name: str, args: dict[str, Any], user: User, db: Session
) -> tuple[Any, PendingActionOut | None]:
    """Handle one model tool call. READ runs now; WRITE returns a pending action."""
    if name in WRITE_TOOL_NAMES:
        try:
            validated = _validate_write_args(name, args)
        except ValueError as exc:
            logger.warning(
                "dealer_chat tool=%s dealer_id=%s status=bad_args", name, user.id
            )
            return {"error": str(exc), "status_code": 400}, None
        token = make_confirm_token(user.id, name, validated)
        pending = PendingActionOut(
            tool=name,
            args=validated,
            description=_describe_write(name, validated),
            confirmation_token=token,
        )
        logger.info(
            "dealer_chat tool=%s dealer_id=%s args=%s status=pending_confirmation",
            name,
            user.id,
            sorted(validated.keys()),
        )
        return (
            {
                "status": "pending_confirmation",
                "message": "Action NOT executed. The dealer must press Confirm in the chat UI.",
            },
            pending,
        )
    return execute_dealer_tool(name, args, user, db), None


# ---------------------------------------------------------------- LLM runners
class _Budget:
    """Tracks provider token usage so one request cannot exceed the cap."""

    def __init__(self, cap: int):
        self.cap = cap
        self.used = 0
        self.exhausted = False

    def add(self, tokens: int) -> None:
        self.used += max(0, tokens)
        if self.used >= self.cap:
            self.exhausted = True


async def _run_anthropic(
    messages: list[dict[str, Any]], user: User, db: Session, budget: _Budget
) -> tuple[str, list[ToolResultOut], PendingActionOut | None, _Budget]:
    if not ANTHROPIC_API_KEY:
        raise HTTPException(
            status_code=503,
            detail="ANTHROPIC_API_KEY is not configured on the server.",
        )

    url = "https://api.anthropic.com/v1/messages"
    headers = {
        "x-api-key": ANTHROPIC_API_KEY,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    tool_results_out: list[ToolResultOut] = []
    pending_action: PendingActionOut | None = None

    async with httpx.AsyncClient(timeout=45.0) as client:
        for _ in range(MAX_TOOL_ROUNDS):
            if budget.exhausted:
                return (
                    "This request reached the token limit. Please ask a smaller question.",
                    tool_results_out,
                    pending_action,
                    budget,
                )
            payload = {
                "model": ANTHROPIC_MODEL,
                "max_tokens": CHAT_MAX_TOKENS,
                "system": SYSTEM_PROMPT,
                "tools": TOOL_DEFS,
                "messages": messages,
            }
            resp = await client.post(url, headers=headers, json=payload)
            if resp.status_code >= 400:
                logger.error("Anthropic API error status=%s", resp.status_code)
                raise HTTPException(status_code=502, detail="LLM provider request failed.")

            data = resp.json()
            usage = data.get("usage") or {}
            budget.add(int(usage.get("input_tokens", 0)) + int(usage.get("output_tokens", 0)))
            content = data.get("content", [])
            tool_uses = [c for c in content if c.get("type") == "tool_use"]

            if not tool_uses:
                text_parts = [c.get("text", "") for c in content if c.get("type") == "text"]
                return "\n".join(p for p in text_parts if p).strip(), tool_results_out, pending_action, budget

            messages.append({"role": "assistant", "content": content})
            result_blocks = []
            for tu in tool_uses:
                tname = tu.get("name", "")
                targs = tu.get("input") or {}
                if tname in WRITE_TOOL_NAMES and pending_action is not None:
                    out: Any = {"error": "Only one write action can be proposed per turn."}
                    pending_here = None
                else:
                    out, pending_here = stage_dealer_tool(tname, targs, user, db)
                    if pending_here is not None:
                        pending_action = pending_here
                tool_results_out.append(ToolResultOut(tool=tname, data=out))
                result_blocks.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": tu.get("id"),
                        "content": json.dumps(out, ensure_ascii=False),
                    }
                )
            messages.append({"role": "user", "content": result_blocks})

    return (
        "I reached the maximum number of tool steps for this request. Please narrow your question.",
        tool_results_out,
        pending_action,
        budget,
    )


async def _run_openai(
    messages: list[dict[str, Any]], user: User, db: Session, budget: _Budget
) -> tuple[str, list[ToolResultOut], PendingActionOut | None, _Budget]:
    if not OPENAI_API_KEY:
        raise HTTPException(
            status_code=503,
            detail="OPENAI_API_KEY is not configured on the server.",
        )

    url = f"{OPENAI_BASE_URL}/chat/completions"
    headers = {
        "Authorization": f"Bearer {OPENAI_API_KEY}",
        "Content-Type": "application/json",
    }
    openai_tools = [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t["description"],
                "parameters": t["input_schema"],
            },
        }
        for t in TOOL_DEFS
    ]
    conv = [{"role": "system", "content": SYSTEM_PROMPT}, *messages]
    tool_results_out: list[ToolResultOut] = []
    pending_action: PendingActionOut | None = None

    async with httpx.AsyncClient(timeout=45.0) as client:
        for _ in range(MAX_TOOL_ROUNDS):
            if budget.exhausted:
                return (
                    "This request reached the token limit. Please ask a smaller question.",
                    tool_results_out,
                    pending_action,
                    budget,
                )
            payload = {
                "model": OPENAI_MODEL,
                "max_tokens": CHAT_MAX_TOKENS,
                "tools": openai_tools,
                "messages": conv,
            }
            resp = await client.post(url, headers=headers, json=payload)
            if resp.status_code >= 400:
                logger.error("OpenAI API error status=%s", resp.status_code)
                raise HTTPException(status_code=502, detail="LLM provider request failed.")

            data = resp.json()
            usage = data.get("usage") or {}
            budget.add(int(usage.get("total_tokens", 0)))
            msg = data["choices"][0]["message"]
            tool_calls = msg.get("tool_calls") or []
            if not tool_calls:
                return (msg.get("content") or "").strip(), tool_results_out, pending_action, budget

            conv.append(msg)
            for tc in tool_calls:
                fn = tc.get("function") or {}
                tname = fn.get("name", "")
                try:
                    targs = json.loads(fn.get("arguments") or "{}")
                except json.JSONDecodeError:
                    targs = {}
                if tname in WRITE_TOOL_NAMES and pending_action is not None:
                    out: Any = {"error": "Only one write action can be proposed per turn."}
                else:
                    out, pending_here = stage_dealer_tool(tname, targs, user, db)
                    if pending_here is not None:
                        pending_action = pending_here
                tool_results_out.append(ToolResultOut(tool=tname, data=out))
                conv.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.get("id"),
                        "content": json.dumps(out, ensure_ascii=False),
                    }
                )

    return (
        "I reached the maximum number of tool steps for this request. Please narrow your question.",
        tool_results_out,
        pending_action,
        budget,
    )


# ---------------------------------------------------------------- endpoints
@router.post("/chat", response_model=ChatResponse)
async def dealer_chat(
    payload: ChatRequest,
    user: User = Depends(dealer_only),
    db: Session = Depends(get_db),
):
    _check_rate_limit(user.id)

    # Confirmation path: run the previously proposed write action.
    if payload.confirmation_token:
        try:
            tool, args = verify_confirm_token(payload.confirmation_token, user.id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        result = execute_confirmed_write(tool, args, user, db)
        if isinstance(result, dict) and result.get("error"):
            reply = f"Action failed: {result['error']}"
        else:
            reply = f"Done. The action '{tool}' completed."
        return ChatResponse(
            reply=reply,
            tool_results=[ToolResultOut(tool=tool, data=result)],
            provider=LLM_PROVIDER,
        )

    if not payload.message or not payload.message.strip():
        raise HTTPException(status_code=422, detail="message is required")

    trimmed_history = payload.history[-CHAT_HISTORY_LIMIT:]
    messages = [{"role": m.role, "content": m.content} for m in trimmed_history]
    messages.append({"role": "user", "content": payload.message})

    budget = _Budget(CHAT_TOKEN_CAP_PER_REQUEST)
    if LLM_PROVIDER == "openai":
        reply, tool_results, pending, budget = await _run_openai(messages, user, db, budget)
    elif LLM_PROVIDER == "anthropic":
        reply, tool_results, pending, budget = await _run_anthropic(messages, user, db, budget)
    else:
        raise HTTPException(status_code=500, detail=f"Unsupported LLM_PROVIDER: {LLM_PROVIDER}")

    logger.info(
        "dealer_chat request dealer_id=%s tools=%s tokens=%s pending=%s",
        user.id,
        [t.tool for t in tool_results],
        budget.used,
        pending.tool if pending else None,
    )
    return ChatResponse(
        reply=reply,
        tool_results=tool_results,
        pending_action=pending,
        provider=LLM_PROVIDER,
    )


@router.post("/stt")
async def dealer_stt(
    audio: UploadFile = File(...),
    language: str | None = None,
    user: User = Depends(dealer_only),
):
    """Fallback speech-to-text endpoint using OpenAI Whisper API."""
    _check_rate_limit(user.id)
    if not STT_API_KEY:
        raise HTTPException(
            status_code=503,
            detail="STT_API_KEY / OPENAI_API_KEY is not configured for voice transcription.",
        )

    audio_bytes = await audio.read()
    if not audio_bytes or len(audio_bytes) > 10 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Invalid audio file size (max 10 MB).")

    files = {"file": (audio.filename or "audio.webm", audio_bytes, audio.content_type or "audio/webm")}
    data: dict[str, str] = {"model": STT_MODEL}
    if language and language in {"en", "ur", "hi"}:
        data["language"] = language

    async with httpx.AsyncClient(timeout=45.0) as client:
        resp = await client.post(
            f"{STT_BASE_URL}/audio/transcriptions",
            headers={"Authorization": f"Bearer {STT_API_KEY}"},
            data=data,
            files=files,
        )
    if resp.status_code >= 400:
        logger.error("STT API error status=%s", resp.status_code)
        raise HTTPException(status_code=502, detail="Speech-to-text request failed.")

    text = resp.json().get("text", "").strip()
    return {"text": text}
