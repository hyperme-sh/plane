"""Owner and machine API contracts with the existing serialized row fixture."""
from unittest.mock import AsyncMock,patch
from uuid import UUID
from fastapi import Response,HTTPException
from hypermesh_service import bot_continue_routes as routes, bot_routes as bots
from test_bot_machine_routes import MachineRouteTests
from test_bot_continue import ContinueTests

class ContinueRouteTests(MachineRouteTests):
    async def test_owner_start_machine_snapshot_and_owner_control(self):
        fixture=ContinueTests();fixture.setUp()
        self.state=fixture.state;self.fixture=fixture
        self.bound={k:fixture.identity[k] for k in ('device_id','organization_id','owner_sub')}
        self.registration.return_value=self.bound;self.runtime.return_value=UUID(fixture.device)
        scope=routes.Scope(version=1,request_id=fixture.op,device_id=fixture.device,assignment_id=fixture.assignment,session_id=fixture.session,workspace='/project')
        result=await routes.snapshot(UUID(self.state['bot_id']),scope,self.request(),Response())
        self.assertEqual(result['run']['state'],'running')
        with self.assertRaises(HTTPException):await routes.snapshot(UUID(self.state['bot_id']),scope,self.request('hm_bot_secret'),Response())
        control=routes.Control(**scope.model_dump(),run_id=fixture.run,revision=result['run']['revision'],action='pause')
        with patch.object(bots,'owner',AsyncMock(return_value=fixture.auth)):
            result=await routes.control(UUID(self.state['bot_id']),control,self.request('owner-session'),Response())
        self.assertEqual(result['run']['state'],'paused')
        result=await routes.snapshot(UUID(self.state['bot_id']),scope,self.request(),Response())
        self.assertEqual(result['run']['state'],'paused')
