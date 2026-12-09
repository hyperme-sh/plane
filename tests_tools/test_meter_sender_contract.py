"""Private command protocol checked without service dependencies or a network."""
import importlib.util
import json
from pathlib import Path
import httpx
import pytest

source=Path(__file__).resolve().parents[1]/'products/hypermesh/src/hypermesh_service/meter_sender.py'
spec=importlib.util.spec_from_file_location('meter_sender_contract',source)
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
TERMS=dict(scope={'tenant_id':'tenant','subject_id':'subject'},resource='lease:lease',contract_id='contract',
           meters=['token_digest_count'],per_1k_token_cents=15)
USAGE=dict(scope=TERMS['scope'],resource=TERMS['resource'],meter='token_digest_count',quantity={'amount':100,'unit':'tokens'})


def test_lost_ack_retries_same_key_and_terms():
    seen=[]
    def send(request):
        body=json.loads(request.content);seen.append((request.url.path,request.headers.get('Idempotency-Key'),body))
        if request.url.path.endswith('meter-terms'):
            return httpx.Response(200,json={'resource':body['resource'],'contract_id':body['contract_id']})
        if len(seen)==2:raise httpx.ReadTimeout('lost acknowledgement')
        return httpx.Response(200,json=body|{'usage_id':'stored-usage'})
    sender=module.MeterSender('https://payment.example/api/v1','isolated-test-token',transport=httpx.MockTransport(send))
    try:
        with pytest.raises(httpx.ReadTimeout):sender('reading-id',{'terms':TERMS,'usage':USAGE})
        sender('reading-id',{'terms':TERMS,'usage':USAGE})
        assert seen[:2]==seen[2:]
    finally:sender.close()


@pytest.mark.parametrize('bad',[{},USAGE|{'usage_id':'stored','quantity':{'amount':999,'unit':'tokens'}},USAGE|{'usage_id':''}])
def test_changed_ack_is_not_success(bad):
    def send(request):
        if request.url.path.endswith('meter-terms'):
            return httpx.Response(200,json={k:TERMS[k] for k in ('resource','contract_id')})
        return httpx.Response(200,json=bad)
    sender=module.MeterSender('https://payment.example/api/v1','isolated-test-token',transport=httpx.MockTransport(send))
    try:
        with pytest.raises(RuntimeError):sender('reading-id',{'terms':TERMS,'usage':USAGE})
    finally:sender.close()


def test_configuration_is_default_off_and_requires_explicit_destination():
    assert module.configured({}) is None
    with pytest.raises(ValueError):module.configured({'HYPERMESH_DIGEST_METERS_ENABLED':'true'})
    with pytest.raises(ValueError):module.configured({'HYPERMESH_DIGEST_METERS_ENABLED':'yes'})
