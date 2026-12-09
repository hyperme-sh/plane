"""Test-only owner API server for payment cross-service PostgreSQL regressions."""

import sys
import uvicorn
from fastapi import FastAPI
from hypermesh_service.billing_api import configure_billing_engine, router

app = FastAPI()
configure_billing_engine(app)
app.include_router(router, prefix="/api/v1")
if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
