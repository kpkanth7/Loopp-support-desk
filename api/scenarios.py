"""Fictional customers and starting invoices for the three billing scenarios."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Scenario:
    name: str
    workspace: str
    question: str
    amount: int
    days_ago: int


SCENARIOS = {
    "Pro": Scenario(
        "Jamie Davis",
        "Fieldwork Studio",
        "Check a studio renewal or find a refund receipt.",
        2400,
        5,
    ),
    "Starter": Scenario(
        "Mina Patel",
        "Individual subscriber",
        "Look up a personal charge or check the Starter refund window.",
        1200,
        5,
    ),
    "Contract": Scenario(
        "Rowan Brooks",
        "Northline Labs · Billing admin",
        "Review a team invoice or check the status of a contract case.",
        18000,
        2,
    ),
}


def scenario_for(account):
    return "Contract" if account["contract"] == "negotiated" else account["tier"]


def workspace_capabilities(account):
    return {
        "renewal_path": "human_review" if scenario_for(account) == "Contract" else "simulated_refund",
        "record_scope": "current_workspace",
        "contract_terms_available": False,
        "support_channels": ["chat", "voice"],
    }
