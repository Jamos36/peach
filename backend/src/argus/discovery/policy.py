"""Publication guard (Publication policy, 08A acceptance). A discovery may appear in an investigation; it never
publishes, notifies or creates an alert by itself. 15A/15B call `may_publish` before any publication path: a
manual alert is a separate analyst action under its own route and checks, and automated publication needs the
approvals of 15B/15C, which no discovery basis carries.
"""

from .candidates import Candidate


def publication_block(item: Candidate | object) -> str:
    """Why `item` cannot publish: isolated_deviation (one baseline deviation, one source, one day),
    analyst_selection (a finding kept from analyst-selected evidence, 21B) or discovery_only (any other basis)."""
    basis = getattr(item, "basis", None)
    if getattr(basis, "kind", None) == "analyst_selection":
        return "analyst_selection"
    if isinstance(basis, Candidate):  # a stored finding keeps its candidate as basis
        basis = basis.basis
    return "isolated_deviation" if basis == "isolated_deviation" else "discovery_only"


def may_publish(item: object) -> bool:
    """Always False for candidates and discovery findings: discovery has no publication path. The reason to show
    is `publication_block(item)`."""
    return False
