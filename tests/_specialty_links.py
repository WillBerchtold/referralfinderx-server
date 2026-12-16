"""Turn on a test organization's specialty links (`organizations.specialty_links`): office saves write specialty
links and search uses the widened specialty names."""
from __future__ import annotations


def turn_on_specialty_links(org) -> None:
    """Set `org.specialty_links`. Never flushes."""
    org.specialty_links = True
