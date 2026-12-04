"""FastAPI sidecar daemon entrypoint with WebSocket /ws, /api/query, and /api/health."""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .artifacts import SceneArtifactBuilder
from .capture import ScreenCapturer
from .config import PROJECT_ROOT, AppConfig, load_config
from .db import MemoryStore
from .dispatcher import EventDispatcher
from .hotkeys import Win32HotkeyMonitor
from .ocr import WinRTOcrEngine
from .router import ModelRouter
from .schemas import DossierImportRequest, IntentType, QueryPayload

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


def create_app(
    config: AppConfig | None = None,
    *,
    enable_hotkeys: bool | None = None,
) -> FastAPI:
    """Create and wire the FastAPI sidecar application."""
    cfg = config or load_config(os.environ.get("LOREMASTER_CONFIG"))
    hotkeys_enabled = (
        enable_hotkeys
        if enable_hotkeys is not None
        else os.environ.get("LOREMASTER_DISABLE_HOTKEYS", "0") != "1"
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db_path = cfg.storage.resolve_db_path(PROJECT_ROOT)
        store = MemoryStore(db_path)
        if cfg.storage.seed_demo_data:
            store.seed_demo_data()

        capturer = ScreenCapturer(
            backend=cfg.capture.backend,
            subtitle_crop_ratio=cfg.capture.subtitle_crop_ratio,
        )
        ocr_engine = WinRTOcrEngine(language=cfg.ocr.language)
        router = ModelRouter(cfg.model_router)
        artifacts_dir = cfg.artifacts.resolve_output_dir(PROJECT_ROOT)
        artifact_builder = SceneArtifactBuilder(
            output_dir=artifacts_dir,
            config=cfg.artifacts,
            store=store,
            server_host=cfg.server.host,
            server_port=cfg.server.port,
        )
        dispatcher = EventDispatcher(
            store=store,
            capturer=capturer,
            ocr=ocr_engine,
            router=router,
            artifact_builder=artifact_builder,
            artifacts_config=cfg.artifacts,
        )

        monitor: Win32HotkeyMonitor | None = None
        if hotkeys_enabled:
            loop = asyncio.get_running_loop()
            monitor = Win32HotkeyMonitor(
                dispatcher=dispatcher,
                loop=loop,
                who_is_keys=cfg.hotkeys.who_is_this,
                capture_artifact_keys=cfg.hotkeys.capture_artifact,
                quicksave_keys=[cfg.hotkeys.quicksave] if cfg.hotkeys.quicksave else [],
                poll_hz=cfg.hotkeys.poll_hz,
            )
            monitor.start()

        app.state.config = cfg
        app.state.store = store
        app.state.capturer = capturer
        app.state.ocr = ocr_engine
        app.state.router = router
        app.state.artifact_builder = artifact_builder
        app.state.dispatcher = dispatcher
        app.state.hotkey_monitor = monitor

        try:
            yield
        finally:
            if monitor is not None:
                monitor.stop()
            await router.close()
            ocr_engine.close()
            capturer.close()
            store.close()

    app = FastAPI(
        title="RPG Loremaster Core Daemon",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    overlay_dir = PROJECT_ROOT / "overlay-ui"
    if (overlay_dir / "src").exists():
        app.mount("/src", StaticFiles(directory=str(overlay_dir / "src")), name="overlay-src")

    @app.get("/api/health")
    async def health():
        return {
            "status": "ok",
            "capture_backend": app.state.capturer.backend_name,
            "llm_enabled": app.state.config.model_router.enabled,
            "model": app.state.config.model_router.fast_text_model,
            "artifacts_dir": str(app.state.artifact_builder.output_dir),
            "hotkeys": app.state.config.hotkeys.who_is_this,
            "capture_hotkeys": app.state.config.hotkeys.capture_artifact,
        }

    @app.post("/api/query")
    async def post_query(payload: QueryPayload):
        result = await app.state.dispatcher.dispatch(payload)
        return JSONResponse(content=result)

    @app.get("/api/artifacts")
    async def list_artifacts(
        status: str | None = Query(default=None),
        game_title: str | None = Query(default=None),
        limit: int = Query(default=20, ge=1, le=200),
    ):
        items = app.state.store.list_artifacts(
            status=status,
            game_title=game_title,
            limit=limit,
        )
        return {"items": [item.model_dump() for item in items]}

    @app.post("/api/artifacts/capture")
    async def capture_artifact(payload: QueryPayload | None = None):
        effective = payload or QueryPayload(source="api", intent=IntentType.CAPTURE_ARTIFACT)
        if effective.intent not in (IntentType.CAPTURE_ARTIFACT, IntentType.PASSIVE_CAPTURE):
            effective = effective.model_copy(update={"intent": IntentType.CAPTURE_ARTIFACT})
        result = await app.state.dispatcher.dispatch(effective)
        return JSONResponse(content=result)

    @app.post("/api/dossiers/import")
    async def import_dossiers(req: DossierImportRequest):
        summary = app.state.store.import_dossiers(
            req.dossiers,
            artifact_uids=req.mark_artifacts_processed,
            analysis_notes=req.analysis_notes,
        )
        return {"status": "ok", **summary}

    @app.get("/overlay")
    async def serve_overlay_html():
        index_path = Path(overlay_dir) / "index.html"
        if index_path.exists():
            return FileResponse(str(index_path))
        return JSONResponse({"error": "overlay-ui/index.html not found"}, status_code=404)

    @app.websocket("/ws")
    async def websocket_endpoint(ws: WebSocket):
        dispatcher: EventDispatcher = app.state.dispatcher
        await dispatcher.register_client(ws)
        try:
            while True:
                raw_msg = await ws.receive_text()
                # Allow UI / voice adapters to send QueryPayload JSON over the same WS channel
                try:
                    payload = QueryPayload.model_validate_json(raw_msg)
                except Exception:
                    continue
                await dispatcher.dispatch(payload)
        except WebSocketDisconnect:
            await dispatcher.unregister_client(ws)

    return app


app = create_app()


def main() -> None:
    import uvicorn

    cfg = load_config(os.environ.get("LOREMASTER_CONFIG"))
    uvicorn.run(
        "app.main:app",
        host=cfg.server.host,
        port=cfg.server.port,
        reload=False,
        log_level="info",
    )


if __name__ == "__main__":
    main()
