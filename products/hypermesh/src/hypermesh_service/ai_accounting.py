"""Scoped inference accounting, independent of pricing and provider protocols."""
import hashlib
import json
import time
from dataclasses import asdict

from controlplane_accounting import AccountingError, Mutation, Quantity, Scope


class InferenceAccounting:
    def __init__(self, backend, journal, *, mode, model_resources=None, input_limits=None, organization_id=None):
        self.backend, self.journal, self.mode = backend, journal, mode
        self.model_resources = model_resources or {}
        self.input_limits = input_limits or {}
        self.organization_id = organization_id

    def for_organization(self, actor, organization_id, request_id):
        from controlplane_accounting.organization import OrganizationBackend
        async def entitlement_reference(scope, resource):
            row = await self.journal.read(scope, request_id)
            if (row.get('organization_id') != str(organization_id)
                    or row['mode'] != 'org:' + self.mode or row['resource'] != resource):
                raise AccountingError('forbidden')
            return row.get('accounting_ref')
        backend = OrganizationBackend(self.backend, actor=actor,
            organization_id=str(organization_id), entitlement_reference=entitlement_reference)
        return InferenceAccounting(backend, self.journal, mode='org:' + self.mode,
            model_resources=self.model_resources, input_limits=self.input_limits,
            organization_id=str(organization_id))

    def check_binding(self, row):
        if row['mode'] != self.mode or row.get('organization_id') != self.organization_id:
            raise AccountingError('conflict')

    @staticmethod
    def model_resource(model):
        return 'model:' + hashlib.sha256(model.encode()).hexdigest()

    def resource(self, model):
        if self.mode in ('http', 'org:http'):
            if model not in self.model_resources:
                raise AccountingError('forbidden')
            return self.model_resources[model]
        return self.model_resource(model)

    async def prepare(self, scope, request_id, *, model, prompt, max_tokens):
        Quantity(max_tokens, 'tokens')
        if not 1 <= max_tokens <= 128000:
            raise AccountingError('invalid_request')
        payload = json.dumps([model, prompt, max_tokens, self.mode], separators=(',', ':'))
        fingerprint = hashlib.sha256(payload.encode()).hexdigest()
        try:
            row = await self.journal.read(scope, request_id)
        except AccountingError as exc:
            if exc.code != 'not_found': raise
            resource = self.resource(model)
            input_limit = self.input_limits.get(model)
            if type(input_limit) is not int or not 1 <= input_limit <= 2**31-1:
                raise AccountingError('forbidden')
            row = await self.journal.create(scope, request_id, {
                'fingerprint': fingerprint, 'stage': 'pending', 'mode': self.mode,
                'organization_id': self.organization_id,
                'resource': resource, 'quantity': asdict(Quantity(input_limit + max_tokens, 'tokens')),
                'model': model, 'max_tokens':max_tokens, 'input_limit':input_limit,
            })
        self.check_binding(row)
        if row['fingerprint'] != fingerprint:
            raise AccountingError('conflict')
        if row['stage'] == 'cancel_pending':
            await self.cancel_before_start(scope, request_id, row['failure_code'])
        if row['stage'] == 'cancelled': raise AccountingError(row['failure_code'])
        if row['stage'] != 'pending': return row
        resource, quantity = row['resource'], Quantity(**row['quantity'])
        def mutation(operation):
            return Mutation(scope, f'inference.{request_id}.{operation}')
        caps = await self.backend.capabilities(scope)
        if self.organization_id is not None and not caps.reference_entitlements:
            raise AccountingError('unsupported')
        required = {'quote', 'reserve', 'commit', 'release', 'record_usage', 'entitlement'}
        if not required <= set(caps.operations) or 'tokens' not in caps.units:
            raise AccountingError('unsupported')
        quote = await self.backend.quote(mutation('quote'), resource, quantity)
        reservation = await self.backend.reserve(mutation('reserve'), quote.quote_id, quantity)
        row = await self.journal.transition(scope, request_id, 'pending', {
            'stage': 'reserved', 'accounting_ref': reservation.reservation_id,
            'expires_at': reservation.expires_at,
        })
        if row['stage'] != 'reserved': return row
        if reservation.expires_at < int(time.time()) + 180:
            await self.cancel_before_start(scope, request_id, 'expired')
        entitlement = await self.backend.entitlement(scope, resource)
        if not entitlement.allowed or entitlement.resource != resource or entitlement.expires_at <= int(time.time()):
            await self.cancel_before_start(scope, request_id, 'forbidden')
        return row

    async def cancel_before_start(self, scope, request_id, code):
        self.check_binding(await self.journal.read(scope, request_id))
        row = await self.journal.transition(scope, request_id, 'reserved',
            {'stage':'cancel_pending', 'failure_code':code})
        if row['stage'] == 'cancel_pending':
            try:
                await self.backend.release(Mutation(scope,f'inference.{request_id}.denied-release'),
                    row['accounting_ref'], Quantity(**row['quantity']))
            except AccountingError as exc:
                if exc.code != 'expired': raise
            await self.journal.transition(scope,request_id,'cancel_pending',{'stage':'cancelled'})
        elif row['stage'] != 'cancelled':
            raise AccountingError('conflict')
        raise AccountingError(row['failure_code'])

    async def claim(self, scope, request_id):
        row = await self.journal.read(scope, request_id)
        self.check_binding(row)
        if row['mode'] != self.mode:
            raise AccountingError('conflict')
        if row['stage'] != 'reserved':
            raise AccountingError('conflict')
        entitlement = await self.backend.entitlement(scope, row['resource'])
        if not entitlement.allowed or entitlement.resource != row['resource'] or entitlement.expires_at <= int(time.time()):
            await self.cancel_before_start(scope, request_id, 'forbidden')
        if row['expires_at'] < int(time.time()) + 120:
            await self.cancel_before_start(scope, request_id, 'expired')
        return await self.journal.transition(scope, request_id, 'reserved', {'stage': 'running'}, strict=True)

    async def measured(self, scope, request_id, *, text, input_tokens, output_tokens, outcome='complete'):
        # No coercion, guesses from output length, float arithmetic or saturation.
        inp, out = Quantity(input_tokens, 'tokens'), Quantity(output_tokens, 'tokens')
        total = Quantity(inp.amount + out.amount, 'tokens')
        row = await self.journal.read(scope, request_id)
        self.check_binding(row)
        overrun = inp.amount > row['input_limit'] or out.amount > row['max_tokens']
        if overrun: outcome = 'usage_exceeded_bound'
        result = {'text': text, 'input_tokens': inp.amount, 'output_tokens': out.amount,
                  'outcome': outcome}
        if row['stage'] in ('measured', 'complete'):
            if row['result'] != result:
                raise AccountingError('conflict')
            return row
        return await self.journal.transition(scope, request_id, 'running',
            {'stage': 'measured', 'result': result}, strict=True)

    async def finish(self, scope, request_id):
        row = await self.journal.read(scope, request_id)
        self.check_binding(row)
        if row['mode'] != self.mode or row['stage'] not in ('measured', 'complete'):
            raise AccountingError('conflict')
        if row['stage'] == 'complete':
            return row
        result = row['result']
        quantity = Quantity(result['input_tokens'] + result['output_tokens'], 'tokens')
        def mutation(operation):
            return Mutation(scope, f'inference.{request_id}.{operation}')
        # Metering has its own key, so a failed commit cannot duplicate usage.
        await self.backend.record_usage(mutation('usage'), 'inference.tokens', row['resource'], quantity)
        funded = min(quantity.amount, row['quantity']['amount'])
        status = 'accepted'
        try:
            await self.backend.commit(mutation('commit'), row['accounting_ref'], Quantity(funded, 'tokens'))
        except AccountingError as exc:
            if exc.code != 'expired': raise
            # Replay precedes expiry at the contract boundary: expired means the
            # original commit never succeeded. Keep measured debt explicitly.
            funded = 0
            status = 'expired_unfunded'
        if status == 'accepted':
            try:
                await self.backend.release(mutation('release'), row['accounting_ref'],
                    Quantity(row['quantity']['amount'] - funded, 'tokens'))
            except AccountingError as exc:
                if exc.code != 'expired': raise
                # The commit was confirmed; unused expired capacity is already
                # returned by the backend. Do not retry an impossible release.
        return await self.journal.transition(scope, request_id, 'measured',
            {'stage':'complete', 'accounting_status':status, 'unfunded_tokens':max(0, quantity.amount-funded)})
