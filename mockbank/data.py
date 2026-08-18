"""In-memory fixture data for the mock core-banking system.

Deliberately fake. No real PII, no real account numbers - see brief section 9 ground rules.
Member numbers are 5 digits; the shapes mimic what a US CU core would expose.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal


@dataclass
class Account:
    number: str
    kind: str  # "Savings" | "Checking" | "Certificate"
    balance: Decimal
    status: str = "Open"


@dataclass
class Member:
    member_id: str
    first_name: str
    last_name: str
    ssn_last4: str
    branch: str
    status: str  # "Active" | "Closed" | "Restricted"
    accounts: list[Account] = field(default_factory=list)

    @property
    def full_name(self) -> str:
        return f"{self.last_name}, {self.first_name}"

    def account_of(self, kind: str) -> Account | None:
        return next((a for a in self.accounts if a.kind == kind), None)


MEMBERS: dict[str, Member] = {
    "12345": Member(
        member_id="12345",
        first_name="Dana",
        last_name="Whitfield",
        ssn_last4="4417",
        branch="Riverbend",
        status="Active",
        accounts=[
            Account("0001-12345-S01", "Savings", Decimal("4823.19")),
            Account("0001-12345-C01", "Checking", Decimal("1150.02")),
        ],
    ),
    "23456": Member(
        member_id="23456",
        first_name="Marcus",
        last_name="Oyelaran",
        ssn_last4="9032",
        branch="Northgate",
        status="Active",
        accounts=[
            Account("0001-23456-S01", "Savings", Decimal("192.40")),
        ],
    ),
    # Used to exercise PERMISSION_DENIED as a *business outcome*, not a crash.
    "34567": Member(
        member_id="34567",
        first_name="Priya",
        last_name="Raghunathan",
        ssn_last4="1288",
        branch="Executive",
        status="Restricted",
        accounts=[
            Account("0001-34567-S01", "Savings", Decimal("88231.77")),
        ],
    ),
}


def find_member(member_id: str) -> Member | None:
    return MEMBERS.get(member_id.strip())


#: Sub-account products an operator can open. Deliberately small.
PRODUCTS: dict[str, str] = {
    "S02": "Vacation Club Savings",
    "S03": "Holiday Club Savings",
    "C02": "Secondary Checking",
}

#: Every posting that has happened, newest last. A real core would have a
#: journal; this is the smallest thing that makes double-posting *visible*.
POSTINGS: list[dict[str, str]] = []


def open_subaccount(member: Member, product: str, deposit: str) -> str:
    """Open a sub-account. **Deliberately not idempotent.**

    Calling this twice with identical arguments creates two accounts, exactly as
    a real core would. That is the point: it makes "a replay that recovers by
    re-running its own steps" a genuinely dangerous operation rather than a
    hypothetical one, which is what the safety model has to be tested against.
    """
    sequence = sum(1 for p in POSTINGS if p["member_id"] == member.member_id) + 1
    number = f"0001-{member.member_id}-{product}"
    member.accounts.append(Account(number, PRODUCTS[product], Decimal(deposit or "0")))
    confirmation = f"CNF-{member.member_id}-{sequence:03d}"
    POSTINGS.append(
        {
            "member_id": member.member_id,
            "product": product,
            "account": number,
            "confirmation": confirmation,
        }
    )
    return confirmation


def postings_for(member_id: str) -> list[dict[str, str]]:
    return [p for p in POSTINGS if p["member_id"] == member_id]


def all_postings() -> list[dict[str, str]]:
    return list(POSTINGS)


def reset_postings() -> int:
    """Clear the journal *and* the accounts it created, so tests start clean."""
    count = len(POSTINGS)
    for posting in POSTINGS:
        member = MEMBERS.get(posting["member_id"])
        if member:
            member.accounts = [a for a in member.accounts if a.number != posting["account"]]
    POSTINGS.clear()
    return count
