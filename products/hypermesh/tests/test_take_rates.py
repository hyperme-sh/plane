"""Required configuration and shared-resolver contracts; no external services."""
import pytest
from hypermesh_service.domain.models import LeaseKind
from hypermesh_service.domain.money import configured_take_bps, validate_take_rates, host_net_cents


@pytest.mark.parametrize('p1,p2', [(10000, 0), (0, 10000), (731, 1643)])
def test_plane_uses_shared_resolver_for_each_kind(monkeypatch, p1, p2):
    monkeypatch.setenv('HYPERMESH_TAKE_BPS_P1', str(p1))
    monkeypatch.setenv('HYPERMESH_TAKE_BPS_P2', str(p2))
    assert validate_take_rates() == {'p1_hardware': p1, 'p2_loaded_model': p2}
    for kind, expected in [(LeaseKind.P1_HARDWARE, p1), (LeaseKind.P2_LOADED_MODEL, p2)]:
        assert configured_take_bps(kind) == expected
        assert host_net_cents(10000, configured_take_bps(kind)) == 10000 - expected


@pytest.mark.asyncio
@pytest.mark.parametrize('name', ['HYPERMESH_TAKE_BPS_P1', 'HYPERMESH_TAKE_BPS_P2'])
@pytest.mark.parametrize('raw', [None, '', ' ', '-1', '10001', '1.5', 'invalid'])
async def test_paid_adapter_refuses_bad_rates_before_starting_resources(monkeypatch, name, raw):
    from hypermesh_service import app as application
    if raw is None:
        monkeypatch.delenv(name, raising=False)
    else:
        monkeypatch.setenv(name, raw)
    monkeypatch.setattr(application, 'billing_available', lambda: True)
    def unexpected(*args, **kwargs):
        pytest.fail('Invalid rates must refuse startup before allocating resources')
    monkeypatch.setattr(application, 'new_seeded_store', unexpected)
    app = application.create_app(enable_db_middleware=False)
    with pytest.raises(ValueError):
        async with app.router.lifespan_context(app):
            pytest.fail('Invalid rates accepted')
