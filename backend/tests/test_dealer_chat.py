"""Tests for dealer chat tool scoping and write confirmation.

Run:  python -m tests.test_dealer_chat   (from the backend directory)
Uses an isolated in-memory SQLite database, never the real one.
No LLM calls are made.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import models  # noqa: F401  (registers models on Base)
from app.database import Base, get_db
from app.main import app
from app.models import Inquiry, LandlordDealerLink, Property, User
from app.routers import dealer_chat
from app.auth import hash_password

engine = create_engine(
    "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
)
TestingSession = sessionmaker(bind=engine)
Base.metadata.create_all(bind=engine)


def override_db():
    db = TestingSession()
    try:
        yield db
    finally:
        db.close()


app.dependency_overrides[get_db] = override_db
client = TestClient(app)


def _register(name, email, role):
    res = client.post(
        "/auth/register",
        json={"name": name, "email": email, "phone": "03000000000", "password": "secret123", "role": role},
    )
    assert res.status_code == 200, res.text
    return res.json()


def _auth(email):
    res = client.post("/auth/login", json={"email": email, "password": "secret123"})
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


def _user_by_email(email):
    db = TestingSession()
    try:
        return db.query(User).filter(User.email == email).first()
    finally:
        db.close()


def main():
    landlord = _register("Ali Landlord", "ali@ll.pk", "landlord")
    dealer_a = _register("Sara Dealer", "sara@dl.pk", "dealer")
    dealer_b = _register("Omar Dealer", "omar@dl.pk", "dealer")
    _auth("ali@ll.pk")
    h_a = _auth("sara@dl.pk")
    h_b = _auth("omar@dl.pk")

    # Landlord adds a property.
    res = client.post(
        "/landlords/properties",
        json={
            "title": "Private House",
            "address": "Street 9",
            "area": "Model Town",
            "city": "Lahore",
            "property_type": "house",
            "monthly_rent": 40000,
        },
        headers=_auth("ali@ll.pk"),
    )
    assert res.status_code == 201, res.text
    prop_id = res.json()["id"]

    # Dealer A gets an active link to the property.
    res = client.post(
        "/dealers/links/invite-landlord",
        json={"email": "ali@ll.pk", "property_id": prop_id},
        headers=h_a,
    )
    assert res.status_code == 201, res.text
    link_id = res.json()["id"]
    res = client.post(f"/landlords/links/{link_id}/approve", headers=_auth("ali@ll.pk"))
    assert res.status_code == 200, res.text

    # Dealer A creates an inquiry on the linked property.
    res = client.post(
        "/dealers/inquiries",
        json={
            "property_id": prop_id,
            "prospective_tenant_name": "Ahmed",
            "contact_number": "03001112222",
        },
        headers=h_a,
    )
    assert res.status_code == 201, res.text
    inquiry_id = res.json()["id"]

    # ---- endpoint auth and role checks ----
    res = client.post("/api/dealer/chat", json={"message": "hi"})
    assert res.status_code == 401, res.text
    res = client.post("/api/dealer/chat", json={"message": "hi"}, headers=_auth("ali@ll.pk"))
    assert res.status_code == 403, res.text

    # ---- tool scoping: Dealer B must not see Dealer A's or landlord's data ----
    db = TestingSession()
    try:
        user_a = _user_by_email("sara@dl.pk")
        user_b = _user_by_email("omar@dl.pk")
        assert user_a.id != user_b.id

        # B lists no properties (A's property is not linked to B).
        out = dealer_chat.execute_dealer_tool("list_properties", {}, user_b, db)
        assert out == [], out
        out = dealer_chat.execute_dealer_tool("list_inquiries", {}, user_b, db)
        assert out == [], out
        out = dealer_chat.execute_dealer_tool("list_linked_landlords", {}, user_b, db)
        assert out == [], out

        # B guessing the property id gets an access error, not data.
        out = dealer_chat.execute_dealer_tool("get_property", {"property_id": prop_id}, user_b, db)
        assert out.get("status_code") == 403, out

        # A can read its own data.
        out = dealer_chat.execute_dealer_tool("list_inquiries", {}, user_a, db)
        assert len(out) == 1 and out[0]["prospective_tenant_name"] == "Ahmed", out

        # ---- write tools are never executed through the read-only path ----
        try:
            dealer_chat.execute_dealer_tool(
                "update_inquiry", {"inquiry_id": inquiry_id, "notes": "hacked"}, user_a, db
            )
            raise AssertionError("write tool must not run via execute_dealer_tool")
        except ValueError:
            pass
        db.expire_all()
        row = db.query(Inquiry).filter(Inquiry.id == inquiry_id).first()
        assert row.notes == "", row.notes

        # ---- write staging returns a pending action, not an executed change ----
        out, pending = dealer_chat.stage_dealer_tool(
            "update_inquiry", {"inquiry_id": inquiry_id, "notes": "called twice"}, user_a, db
        )
        assert pending is not None and pending.tool == "update_inquiry", pending
        assert out["status"] == "pending_confirmation", out
        db.expire_all()
        row = db.query(Inquiry).filter(Inquiry.id == inquiry_id).first()
        assert row.notes == "", "staging must not write to the database"

        # ---- invalid args are rejected at staging ----
        out, pending = dealer_chat.stage_dealer_tool(
            "update_inquiry", {"inquiry_id": "abc"}, user_a, db
        )
        assert pending is None and out.get("status_code") == 400, out
        out, pending = dealer_chat.stage_dealer_tool(
            "update_inquiry", {"inquiry_id": inquiry_id, "dealer_id": user_b.id}, user_a, db
        )
        assert pending is None and out.get("status_code") == 400, out
        out, pending = dealer_chat.stage_dealer_tool(
            "update_inquiry", {"inquiry_id": inquiry_id, "status": "bogus"}, user_a, db
        )
        assert pending is None and out.get("status_code") == 400, out

        # ---- confirmation token is scoped to the dealer ----
        token = pending_token = None
        _, pending = dealer_chat.stage_dealer_tool(
            "update_inquiry", {"inquiry_id": inquiry_id, "notes": "called twice"}, user_a, db
        )
        token = pending.confirmation_token
        pending_token = token
        try:
            dealer_chat.verify_confirm_token(token, user_b.id)
            raise AssertionError("Dealer B must not use Dealer A's confirmation token")
        except ValueError:
            pass
        tool, args = dealer_chat.verify_confirm_token(token, user_a.id)
        assert tool == "update_inquiry" and args["notes"] == "called twice"

        # ---- Dealer B cannot use a confirmed write on Dealer A's inquiry ----
        out = dealer_chat.execute_confirmed_write(
            "update_inquiry", {"inquiry_id": inquiry_id, "notes": "stolen"}, user_b, db
        )
        assert out.get("status_code") == 404, out
        db.expire_all()
        row = db.query(Inquiry).filter(Inquiry.id == inquiry_id).first()
        assert row.notes == "", "Dealer B must not change Dealer A's inquiry"

        # ---- Dealer A confirms and the write executes ----
        out = dealer_chat.execute_confirmed_write(tool, args, user_a, db)
        assert out["notes"] == "called twice", out
        db.expire_all()
        row = db.query(Inquiry).filter(Inquiry.id == inquiry_id).first()
        assert row.notes == "called twice", row.notes

        # ---- tampered / unrelated token is rejected ----
        bad_token = token[:-4] + ("AAAA" if not token.endswith("AAAA") else "BBBB")
        try:
            dealer_chat.verify_confirm_token(bad_token, user_a.id)
            raise AssertionError("tampered token must be rejected")
        except ValueError:
            pass
        # An access token is not a confirmation token.
        access_token = h_a["Authorization"].split(" ", 1)[1]
        try:
            dealer_chat.verify_confirm_token(access_token, user_a.id)
            raise AssertionError("access token must not work as confirmation token")
        except ValueError:
            pass
    finally:
        db.close()

    # ---- confirmation endpoint validates ownership via auth ----
    # A dummy token must fail with 400, not execute anything.
    res = client.post("/api/dealer/chat", json={"confirmation_token": pending_token}, headers=h_b)
    assert res.status_code == 400, res.text

    print("DEALER CHAT TESTS PASSED: scoping, read-only guard, staged write, token ownership")


if __name__ == "__main__":
    main()
