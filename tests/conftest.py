"""Historical test interfaces are confined to the test suite."""
from email_system.runtime import ServiceRuntime
from native_support import NativeClient, NativeCli

ServiceRuntime.test_client=lambda self:NativeClient(self)
ServiceRuntime.test_cli_runner=lambda self:NativeCli(self)


from pathlib import Path
import pytest


@pytest.fixture(autouse=True)
def legacy_workflow_regressions(monkeypatch):
    """Historical tests keep their original rules; v1 application tests opt in explicitly."""
    monkeypatch.setenv('RENTAL_WORKFLOW', 'legacy')
    # Historical fixtures assert the old commercial-address qualification.
    # Current location-policy tests explicitly use the new default (false).
    monkeypatch.setenv('RENTAL_REQUIRE_COMMERCIAL_ADDRESS','true')
    # Retain coverage for the prior operator-managed workflow. Autonomous tests
    # explicitly opt into the new default policy in their runtime configuration.
    monkeypatch.setenv('RENTAL_AUTONOMOUS_ENABLED','false')


@pytest.fixture(autouse=True)
def synthetic_listing_seed(monkeypatch):
    """Use fictitious listings in tests; a normal installation starts empty."""
    from email_system import knowledge
    from email_system.runtime import current_runtime
    original = knowledge.seed_if_empty
    fixture = Path(__file__).parent / "fixtures" / "knowledge_seed.json"

    def seed(database):
        current_runtime.config["KNOWLEDGE_SEED_PATH"] = str(fixture)
        return original(database)

    monkeypatch.setattr(knowledge, "seed_if_empty", seed)
    return original
