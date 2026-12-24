"""Validate opening content without any network or SMTP calls."""

import pytest

from email_system.rentflow_agent.service import opening_for_mail, opening_message


@pytest.mark.parametrize("snapshot", [{}, {"personalize_opening": True}, {
    "personalize_opening": True,
    "records": [{"address": "100 Test Street", "agent_name": "Alex", "price": "$3200/month", "area": "1200 sqft"}],
}])
def test_all_openings_include_requirements(snapshot):
    subject, body = opening_for_mail(snapshot)
    assert "$5,000 USD" in body
    assert "official business address" in body
    assert "occasionally" in body
    assert "not shared with other tenants" in body
    assert "desk and chair" in body
    assert "not for residential use" in body
    assert "what the rent includes" in body
    assert "Kind regards" not in body
    if snapshot.get("records"):
        assert "100 Test Street" in subject
        assert "Alex" in body and "$3200" in body and "1200 sqft" in body


def test_standard_opening_matches_default_path():
    assert opening_message() == opening_for_mail({})[1]
