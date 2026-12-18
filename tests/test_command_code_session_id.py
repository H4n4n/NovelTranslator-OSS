"""Command Code requires a CommandCode-Session-Id header on every Provider API request (2026-12-23)."""
from types import SimpleNamespace as NS

import command_code_provider_transport as transport


def test_session_ids_are_stable_printable_and_per_conversation():
    a = transport.command_code_session_id("novel:translation", 3)
    assert a == transport.command_code_session_id("novel:translation", 3)
    assert a != transport.command_code_session_id("novel:translation", 4)
    assert a != transport.command_code_session_id("other:translation", 3)
    assert a.isascii() and a.isprintable() and len(a) <= 256
    assert transport.command_code_session_headers("n", 1) == {transport.COMMAND_CODE_SESSION_HEADER:
                                                              transport.command_code_session_id("n", 1)}


def test_every_client_sends_a_session_id_by_default():
    made = []

    def factory(**kwargs):
        made.append(kwargs)
        return NS()
    transport.create_command_code_client(api_key="k" * 8, client_factory=factory)
    transport.create_command_code_client(api_key="k" * 8, client_factory=factory, session_id="nt-fixed")
    first, second = (kwargs["default_headers"][transport.COMMAND_CODE_SESSION_HEADER] for kwargs in made)
    assert first.startswith("nt-run-") and second == "nt-fixed"
    assert all(kwargs["max_retries"] == 0 and kwargs["base_url"] == transport.PROVIDER_BASE_URL for kwargs in made)
