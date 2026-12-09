"""Scoped Payment commands with bounded requests and strict acknowledgements."""
import os
from pathlib import Path
import httpx


class MeterSender:
    def __init__(self, base_url, token, *, transport=None):
        url=httpx.URL(base_url)
        if url.scheme not in ('http','https') or not url.host or url.userinfo or url.query or url.fragment:
            raise ValueError('Invalid meter payment destination')
        if not token or token.strip()!=token:raise ValueError('Meter payment credential required')
        self.client=httpx.Client(base_url=base_url.rstrip('/')+'/',headers={'Authorization':'Bearer '+token},
            timeout=10,follow_redirects=False,transport=transport)

    def post(self, path, body, key=None):
        response=self.client.post(path,json=body,headers={'Idempotency-Key':key} if key else {})
        if response.status_code!=200:raise RuntimeError('Meter payment command was not acknowledged')
        try:return response.json()
        except ValueError:raise RuntimeError('Invalid meter payment acknowledgement') from None

    def bind(self, terms):
        result=self.post('payments/internal/accounting/meter-terms',terms)
        if result!={'resource':terms['resource'],'contract_id':terms['contract_id']}:
            raise RuntimeError('Meter terms acknowledgement differs')

    def __call__(self, identifier, command):
        self.bind(command['terms'])
        result=self.post('accounting/record_usage',command['usage'],identifier)
        if (not isinstance(result,dict) or set(result)!={'scope','resource','meter','quantity','usage_id'}
                or not isinstance(result['usage_id'],str) or not result['usage_id']
                or any(result[k]!=v for k,v in command['usage'].items())):
            raise RuntimeError('Meter usage acknowledgement differs')

    def settle(self, terms):
        self.bind(terms)
        body={'scope':terms['scope'],'period':terms['resource']}
        result=self.post('accounting/settle',body,'meter-settle:'+terms['resource'])
        if (not isinstance(result,dict) or result.get('scope')!=body['scope']
                or result.get('period')!=body['period'] or result.get('status')!='accepted'
                or not isinstance(result.get('settlement_id'),str) or not result['settlement_id']):
            raise RuntimeError('Meter settlement was not accepted')

    def close(self):self.client.close()


def configured(env=None):
    env=os.environ if env is None else env
    if env.get('HYPERMESH_DIGEST_METERS_ENABLED','false')=='false':return None
    if env.get('HYPERMESH_DIGEST_METERS_ENABLED')!='true':raise ValueError('Invalid digest meter setting')
    path=env.get('HYPERMESH_METER_PAYMENT_TOKEN_FILE','')
    token=Path(path).read_text().strip() if path else env.get('HYPERMESH_METER_PAYMENT_TOKEN','')
    return MeterSender(env.get('HYPERMESH_METER_PAYMENT_URL',''),token)
