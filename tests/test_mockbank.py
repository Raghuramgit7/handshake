"""MockBank behaviour tests.

These assert the *hostile* properties, not just that pages render. The hostility
is the point: if ids ever become stable or the input gains an accessible name,
the multi-strategy locator resolver stops being load-bearing and the project
stops demonstrating what it claims to demonstrate.
"""

import re

from fastapi.testclient import TestClient

from mockbank.app import app

ID_RE = re.compile(r"ctl00_ContentPlaceHolder1_txtMemberNo_[a-f0-9]{4}")


def signed_in() -> TestClient:
    c = TestClient(app)
    c.post("/login", data={"operator": "jsmith", "password": "x"}, follow_redirects=False)
    return c


def test_unauthenticated_access_bounces_to_login():
    c = TestClient(app)
    r = c.get("/search", follow_redirects=False)
    assert r.status_code == 303
    assert "/login?expired=1" in r.headers["location"]


def test_search_found_redirects_to_detail():
    r = signed_in().post("/search", data={"member_number": "12345"}, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"].endswith("/member/12345")


def test_record_not_found_is_a_page_not_an_error_status():
    """'No such member' is a business outcome: HTTP 200 with a message."""
    r = signed_in().post("/search", data={"member_number": "99999"})
    assert r.status_code == 200
    assert "No member found for 99999." in r.text


def test_validation_error_is_a_page_not_an_error_status():
    r = signed_in().post("/search", data={"member_number": "abc"})
    assert r.status_code == 200
    assert "must be exactly 5 digits." in r.text


def test_permission_denied_renders_200_with_a_wall():
    """Restricted records render an ordinary-looking page, as legacy apps do."""
    r = signed_in().get("/member/34567")
    assert r.status_code == 200
    assert "ACCESS RESTRICTED" in r.text
    assert "not authorized to view member 34567" in r.text


def test_detail_exposes_the_extraction_target():
    r = signed_in().get("/member/12345")
    assert "Savings Balance" in r.text
    assert "$4,823.19" in r.text


def test_control_ids_are_unstable_across_renders():
    """Forecloses id-based locators. See mockbank/render.py."""
    c = signed_in()
    first = ID_RE.search(c.get("/search").text).group(0)
    second = ID_RE.search(c.get("/search").text).group(0)
    assert first != second


def test_member_number_input_has_no_accessible_name_source():
    """No label-for, placeholder, aria-label or title => empty accessible name,
    so role+name cannot resolve it and label-proximity must."""
    html = signed_in().get("/search").text
    tag = re.search(r'<input type="text" name="member_number"[^>]*>', html).group(0)
    for attr in ("placeholder", "aria-label", "title"):
        assert attr not in tag
    assert 'for="' not in html


def test_submit_button_does_resolve_by_accessible_name():
    """The deliberate asymmetry: buttons carry their text."""
    html = signed_in().get("/search").text
    assert 'value="Search"' in html


# ------------------------------------------------------------ the write flow


def test_the_write_flow_reaches_a_confirmation_screen_before_committing():
    """A confirmation screen is what makes the posting control the thing an
    automation must not clear on its own authority."""
    c = signed_in()
    r = c.post("/member/12345/subaccount/review", data={"product": "S02", "deposit": "250.00"})
    assert "CONFIRM SUB-ACCOUNT" in r.text
    assert "Posting cannot be reversed" in r.text
    assert "Post Sub-Account" in r.text
    assert c.get("/_admin/postings").json()["postings"] == []  # nothing yet


def test_posting_is_not_idempotent():
    """The property the whole safety model is built against: a recovery that
    re-runs its own steps would open a second account."""
    c = signed_in()
    c.post("/_admin/postings/clear")
    payload = {"product": "S03", "deposit": "10.00"}

    first = c.post("/member/23456/subaccount/post", data=payload)
    assert "CNF-23456-001" in first.text

    second = c.post("/member/23456/subaccount/post", data=payload)
    assert "CNF-23456-002" in second.text
    assert "2 sub-accounts have now been posted" in second.text
    assert len(c.get("/_admin/postings").json()["postings"]) == 2

    c.post("/_admin/postings/clear")


def test_the_admin_journal_reports_what_was_committed():
    """Used by tests to assert that a blocked run committed nothing — an
    assertion about the app's state, not about our own logs."""
    c = signed_in()
    c.post("/_admin/postings/clear")
    assert c.get("/_admin/postings").json()["postings"] == []
    c.post("/member/23456/subaccount/post", data={"product": "C02", "deposit": "0"})
    assert len(c.get("/_admin/postings").json()["postings"]) == 1
    c.post("/_admin/postings/clear")
