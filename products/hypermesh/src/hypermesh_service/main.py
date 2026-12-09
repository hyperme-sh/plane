import os

import uvicorn


def register_plane_outbox_probe():
    url = os.environ.get("DATABASE_URL", "").strip()
    if os.environ.get("METRICS_OUTBOX_PROBE") != "1" or not url:
        return None

    from controlplane_api.metrics import register_outbox_probe
    from controlplane_events.store import delivery_counts_sync, normalize_sync_url
    from sqlalchemy import create_engine, text
    from hypermesh_service.database_budget import METRICS_CONNECTIONS, pool_options

    engine = create_engine(
        normalize_sync_url(url), pool_pre_ping=True, **pool_options(METRICS_CONNECTIONS),
        connect_args={"connect_timeout": 2, "options": "-c statement_timeout=2000"},
    )

    def probe():
        with engine.connect() as connection:
            connection.execute(text("SET LOCAL statement_timeout = 2000"))
            return delivery_counts_sync(connection)

    register_outbox_probe(probe)
    return engine


def main() -> None:
    from controlplane_api.metrics import start_metrics_server

    from hypermesh_service.app import app

    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8000"))
    probe_engine = register_plane_outbox_probe()
    try:
        start_metrics_server()
        uvicorn.run(app, host=host, port=port, workers=1)
    finally:
        if probe_engine is not None:
            from controlplane_api.metrics import register_outbox_probe

            register_outbox_probe(None)
            probe_engine.dispose()


if __name__ == "__main__":
    main()
