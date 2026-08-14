"""In-memory fixture data for the mock core-banking system.

Deliberately fake. No real PII, no real account numbers — see brief §9 ground rules.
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
