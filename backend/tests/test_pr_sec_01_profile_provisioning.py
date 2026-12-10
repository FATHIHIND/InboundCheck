"""PR-SEC-01 T4: neutral profile recovery at the update boundary."""

from types import SimpleNamespace
from unittest.mock import MagicMock, call

import pytest

from app.services.supabase_client import DatabaseUnavailableError, SupabaseService


USER_ID = "11111111-1111-4111-8111-111111111111"


def make_service(*, fallback=False, profile=None, update_rows=None, rpc_data=None):
    service = object.__new__(SupabaseService)
    service._in_memory_profiles = {}
    service._allow_in_memory_fallback = lambda: fallback
    client = MagicMock()
    client.table.return_value.select.return_value.eq.return_value.execute.return_value = SimpleNamespace(
        data=[profile] if profile is not None else []
    )
    rows = update_rows if update_rows is not None else [[]]
    client.table.return_value.update.return_value.eq.return_value.execute.side_effect = [
        SimpleNamespace(data=row) for row in rows
    ]
    client.rpc.return_value.execute.return_value = SimpleNamespace(data=rpc_data)
    service._client = client
    return service, client


@pytest.mark.parametrize("outcome", ["created", "exists"])
def test_missing_profile_uses_only_user_id_and_retries_requested_update(outcome):
    updated = {"id": USER_ID, "email": "auth@example.test", "tier": "starter", "subscription_status": "trialing", "full_name": "New"}
    service, client = make_service(update_rows=[[], [updated]], rpc_data=[{"out_outcome": outcome}])

    result = service.update_user_profile(USER_ID, {"full_name": "New"})

    assert result == updated
    client.rpc.assert_called_once_with("provision_neutral_profile", {"p_user_id": USER_ID})
    assert client.table.return_value.update.call_count == 2
    client.table.return_value.update.assert_any_call({"full_name": "New"})
    client.table.return_value.upsert.assert_not_called()
    client.table.return_value.insert.assert_not_called()
    assert client.table.call_args_list == [call("profiles")] * 3


@pytest.mark.parametrize("outcome", ["email_conflict", "no_auth_user", "unexpected", None])
def test_non_success_outcome_fails_closed_without_retry(outcome):
    service, client = make_service(update_rows=[[]], rpc_data=[{"out_outcome": outcome}])

    with pytest.raises(DatabaseUnavailableError):
        service.update_user_profile(USER_ID, {"full_name": "New"})

    assert client.table.return_value.update.call_count == 1
    client.table.return_value.upsert.assert_not_called()


@pytest.mark.parametrize("rpc_data", [None, [], {}, "created", [{"out_outcome": "created"}, {"out_outcome": "exists"}], [{"out_outcome": "created", "extra": "x"}]])
def test_malformed_rpc_response_fails_closed(rpc_data):
    service, client = make_service(update_rows=[[]], rpc_data=rpc_data)

    with pytest.raises(DatabaseUnavailableError):
        service.update_user_profile(USER_ID, {"full_name": "New"})

    assert client.table.return_value.update.call_count == 1
    client.table.return_value.upsert.assert_not_called()


def test_rpc_exception_fails_closed():
    service, client = make_service(update_rows=[[]])
    client.rpc.return_value.execute.side_effect = RuntimeError("private RPC details")

    with pytest.raises(DatabaseUnavailableError):
        service.update_user_profile(USER_ID, {"full_name": "New"})

    client.table.return_value.upsert.assert_not_called()


def test_second_missing_row_fails_closed_after_one_retry():
    service, client = make_service(update_rows=[[], []], rpc_data=[{"out_outcome": "created"}])

    with pytest.raises(DatabaseUnavailableError):
        service.update_user_profile(USER_ID, {"full_name": "New"})

    assert client.table.return_value.update.call_count == 2
    client.rpc.assert_called_once()
    client.table.return_value.upsert.assert_not_called()


def test_recovery_never_sends_hostile_fields_to_provisioning():
    updates = {"full_name": "New", "subscription_status": "active", "tier": "agency", "stripe_customer_id": "cus_hostile", "shopify_shop_domain": "hostile.example"}
    service, client = make_service(update_rows=[[], [{"id": USER_ID, **updates}]], rpc_data=[{"out_outcome": "exists"}])

    service.update_user_profile(USER_ID, updates)

    client.rpc.assert_called_once_with("provision_neutral_profile", {"p_user_id": USER_ID})
    assert client.table.return_value.update.call_count == 2
    client.table.return_value.upsert.assert_not_called()


def test_existing_profile_updates_without_rpc():
    profile = {"id": USER_ID, "tier": "starter", "subscription_tier": "starter", "email": "auth@example.test"}
    service, client = make_service(profile=profile, update_rows=[[{"id": USER_ID, "full_name": "New"}]])

    result = service.update_user_profile(USER_ID, {"full_name": "New"})

    assert result["full_name"] == "New"
    client.rpc.assert_not_called()
    client.table.return_value.upsert.assert_not_called()


def test_get_user_profile_remains_read_only_on_missing_row():
    service, client = make_service()

    assert service.get_user_profile(USER_ID) is None
    client.rpc.assert_not_called()


def test_explicit_memory_fallback_preserves_local_profile_without_upsert():
    service, client = make_service(fallback=True, update_rows=[[]])

    result = service.update_user_profile(USER_ID, {"full_name": "Local"})

    assert result == {"id": USER_ID, "full_name": "Local"}
    assert service._in_memory_profiles[USER_ID] == result
    client.rpc.assert_not_called()
    client.table.return_value.insert.assert_not_called()
    client.table.return_value.upsert.assert_not_called()
    assert client.table.call_args_list == [call("profiles")] * 2

@pytest.mark.asyncio
async def test_billing_get_missing_profile_preserves_response_without_provisioning(monkeypatch):
    from app.api.v1 import billing

    service = MagicMock()
    service.get_user_profile.return_value = None
    service.get_user_domain_count.return_value = 0
    monkeypatch.setattr(billing, "supabase_service", service)

    result = await billing.get_user_subscription(user_id=USER_ID)

    assert result["success"] is True
    assert result["tier"] == "starter"
    assert result["subscription_tier"] == "starter"
    assert result["subscription_status"] == "expired"
    assert result["trial_ends_at"] is None
    assert result["trial_days_remaining"] == 0
    assert result["domain_count"] == 0
    service.update_user_profile.assert_not_called()
    service._client.rpc.assert_not_called()


@pytest.mark.asyncio
async def test_billing_get_existing_expired_profile_normalizes_status(monkeypatch):
    from app.api.v1 import billing

    service = MagicMock()
    service.get_user_profile.return_value = {
        "id": USER_ID,
        "subscription_tier": "starter",
        "subscription_status": "trialing",
        "trial_ends_at": "2020-01-01T00:00:00Z",
    }
    service.get_user_domain_count.return_value = 0
    monkeypatch.setattr(billing, "supabase_service", service)

    result = await billing.get_user_subscription(user_id=USER_ID)

    assert result["subscription_status"] == "expired"
    service.update_user_profile.assert_called_once_with(USER_ID, {"subscription_status": "expired"})
    service._client.rpc.assert_not_called()


@pytest.mark.asyncio
async def test_tier_guard_missing_profile_keeps_402_without_provisioning(monkeypatch):
    from fastapi import HTTPException
    from app.core import tier_guards

    service = MagicMock()
    service.get_user_profile.return_value = None
    monkeypatch.setattr(tier_guards, "supabase_service", service)

    with pytest.raises(HTTPException) as exc:
        await tier_guards.verify_active_subscription_or_trial(user_id=USER_ID)

    assert exc.value.status_code == 402
    assert exc.value.detail == "Free trial expired. Upgrade to a paid plan to maintain continuous inbox protection."
    service.update_user_profile.assert_not_called()
    service._client.rpc.assert_not_called()


@pytest.mark.asyncio
async def test_tier_guard_existing_expired_profile_normalizes_status(monkeypatch):
    from fastapi import HTTPException
    from app.core import tier_guards

    service = MagicMock()
    service.get_user_profile.return_value = {
        "id": USER_ID,
        "subscription_tier": "starter",
        "subscription_status": "trialing",
        "trial_ends_at": "2020-01-01T00:00:00Z",
    }
    monkeypatch.setattr(tier_guards, "supabase_service", service)

    with pytest.raises(HTTPException) as exc:
        await tier_guards.verify_active_subscription_or_trial(user_id=USER_ID)

    assert exc.value.status_code == 402
    service.update_user_profile.assert_called_once()
    assert service.update_user_profile.call_args.args[0] == USER_ID
    assert service.update_user_profile.call_args.args[1]["subscription_status"] == "expired"
    service._client.rpc.assert_not_called()
