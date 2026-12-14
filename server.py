"""
FastAPI Server for Gestalt: Cognitive Topology & Socratic Blueprint Extractor.
Hardened with strict path validation, CORS containment, and SSRF guardrails.
"""

import os
import re
import json
import logging
import threading
from pathlib import Path
from typing import Optional, Dict, Any
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, field_validator

from engine import BlueprintState, ModelClient, BlueprintSynthesizer, Node, Edge, Invariant, HardwareSpecProfiler
from engine.model_client import ALLOWED_PROVIDERS, validate_endpoint_url

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("gestalt.server")

app = FastAPI(title="Gestalt Cognitive Blueprint Extractor", version="1.0.0")

# Security: Restrict CORS to loopback origins to prevent cross-site request forgery
ALLOWED_ORIGINS = [
    "http://localhost:8000",
    "http://127.0.0.1:8000",
    "http://localhost:3000",
    "http://127.0.0.1:3000"
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization"],
)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com data:; "
        "img-src 'self' data: blob:; "
        "connect-src 'self'; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "form-action 'self'; "
        "frame-ancestors 'none'"
    )
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    return response


# Persistent session store & export directory
BASE_DIR = Path(__file__).parent.resolve()
SESSIONS_DIR = BASE_DIR / "sessions"
EXPORT_DIR = BASE_DIR / "export"
SESSIONS_DIR.mkdir(exist_ok=True)
EXPORT_DIR.mkdir(exist_ok=True)

sessions: Dict[str, BlueprintState] = {}
_session_locks: Dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()
model_client = ModelClient()


def _get_session_lock(session_id: str) -> threading.Lock:
    with _locks_guard:
        if session_id not in _session_locks:
            _session_locks[session_id] = threading.Lock()
        return _session_locks[session_id]

def _sanitize_session_id(session_id: str) -> str:
    """Enforces strict alphanumeric session IDs to prevent path traversal."""
    if not re.match(r"^[a-zA-Z0-9_\-]+$", session_id) or len(session_id) > 64:
        raise HTTPException(status_code=400, detail="Invalid session_id format.")
    return session_id

def _save_session_to_disk(state: BlueprintState):
    safe_id = _sanitize_session_id(state.session_id)
    file_path = (SESSIONS_DIR / f"{safe_id}.json").resolve()
    if not file_path.is_relative_to(SESSIONS_DIR):
        raise HTTPException(status_code=400, detail="Path traversal attempt detected.")
    with open(file_path, "w", encoding="utf-8") as f:
        f.write(state.model_dump_json(indent=2))

def _load_sessions_from_disk():
    for f in SESSIONS_DIR.glob("*.json"):
        try:
            with open(f, "r", encoding="utf-8") as fp:
                data = json.load(fp)
                state = BlueprintState(**data)
                sessions[state.session_id] = state
        except Exception as e:
            logger.warning(f"Failed to load session {f}: {e}")

_load_sessions_from_disk()

STATIC_DIR = BASE_DIR / "static"
STATIC_DIR.mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

ALLOWED_TIERS = {"edge", "gateway", "compute", "state", "storage", "security", "presentation"}
ALLOWED_STATE_TYPES = {"stateless", "in-memory", "persistent", "crdt", "append-only"}


def _validate_provider(v: Optional[str]) -> Optional[str]:
    if v is None:
        return v
    if v not in ALLOWED_PROVIDERS:
        raise ValueError(f"Unsupported provider. Must be one of: {', '.join(sorted(ALLOWED_PROVIDERS))}")
    return v


def _validate_endpoint(v: Optional[str]) -> Optional[str]:
    if not v:
        return v
    return validate_endpoint_url(v, allow_cloud=True)


class ProjectRequest(BaseModel):
    seed: str = Field(..., max_length=1000)
    provider: Optional[str] = None
    endpoint: Optional[str] = None
    model: Optional[str] = Field(None, max_length=128)

    @field_validator("provider")
    @classmethod
    def check_provider(cls, v: Optional[str]) -> Optional[str]:
        return _validate_provider(v)

    @field_validator("endpoint")
    @classmethod
    def validate_endpoint(cls, v: Optional[str]) -> Optional[str]:
        return _validate_endpoint(v)

class ProbeResolveRequest(BaseModel):
    session_id: str = Field(..., max_length=64)
    probe_id: str = Field(..., max_length=128)
    option_id: str = Field(..., max_length=128)
    custom_note: Optional[str] = Field(None, max_length=500)

class SynthesizeRequest(BaseModel):
    session_id: str = Field(..., max_length=64)

class ExportRequest(BaseModel):
    session_id: str = Field(..., max_length=64)
    output_directory: Optional[str] = None

@app.get("/")
async def get_index():
    index_path = STATIC_DIR / "index.html"
    if not index_path.exists():
        return JSONResponse({"status": "error", "message": "index.html not created yet"})
    return FileResponse(index_path)

@app.get("/api/status")
def get_model_status():
    """Checks local model connectivity and hardware capabilities."""
    health = model_client.check_health()
    profile = HardwareSpecProfiler.get_profile()
    available_models = health.get("available_models", [])
    model_fits = [profile.evaluate_model_fit(m) for m in available_models] if available_models else []
    return {
        **health,
        "hardware": profile.to_summary_dict(),
        "model_fits": model_fits
    }

@app.get("/api/hardware")
def get_hardware_profile():
    """Returns detailed cross-platform hardware profile and GPU topologies."""
    profile = HardwareSpecProfiler.get_profile()
    return profile.model_dump()

class SettingsRequest(BaseModel):
    provider: Optional[str] = "auto"
    endpoint: Optional[str] = "http://localhost:11434"
    model: Optional[str] = Field("llama3.2:latest", max_length=128)
    api_key: Optional[str] = Field(None, max_length=512)

    @field_validator("provider")
    @classmethod
    def check_provider(cls, v: Optional[str]) -> Optional[str]:
        return _validate_provider(v)

    @field_validator("endpoint")
    @classmethod
    def check_endpoint(cls, v: Optional[str]) -> Optional[str]:
        return _validate_endpoint(v)

@app.post("/api/settings")
def update_settings(req: SettingsRequest):
    """Updates engine configuration (local model, endpoint, or optional cloud key)."""
    if req.provider:
        model_client.provider = req.provider
    if req.endpoint:
        model_client.endpoint = req.endpoint.rstrip("/")
    if req.model:
        model_client.model_name = req.model
    if req.api_key is not None:
        model_client.api_key = req.api_key.strip() if req.api_key else None
    
    return {
        "status": "updated",
        "health": model_client.check_health()
    }

@app.get("/api/sessions")
def list_sessions():
    """Lists all saved blueprints in history."""
    items = []
    for s in sessions.values():
        items.append({
            "session_id": s.session_id,
            "title": s.title,
            "seed": s.seed,
            "convergence_pct": s.convergence_pct,
            "node_count": len(s.nodes),
            "edge_count": len(s.edges),
            "version": s.version
        })
    return items

@app.delete("/api/session/{session_id}")
def delete_session(session_id: str):
    """Deletes a session from memory and disk safely."""
    safe_id = _sanitize_session_id(session_id)
    with _get_session_lock(safe_id):
        if safe_id in sessions:
            del sessions[safe_id]

        file_path = (SESSIONS_DIR / f"{safe_id}.json").resolve()
        if file_path.exists() and file_path.is_relative_to(SESSIONS_DIR):
            file_path.unlink()
    return {"status": "deleted", "session_id": safe_id}

@app.post("/api/project")
def project_seed(req: ProjectRequest):
    """Takes a raw seed concept and projects the initial mental topology."""
    if not req.seed.strip():
        raise HTTPException(status_code=400, detail="Seed cannot be empty.")
    
    if req.provider:
        model_client.provider = req.provider
    if req.endpoint:
        model_client.endpoint = req.endpoint.rstrip("/")
    if req.model:
        model_client.model_name = req.model

    state = model_client.project_initial_blueprint(req.seed)
    sessions[state.session_id] = state
    _save_session_to_disk(state)
    return state.model_dump()

@app.get("/api/session/{session_id}")
def get_session(session_id: str):
    safe_id = _sanitize_session_id(session_id)
    if safe_id not in sessions:
        raise HTTPException(status_code=404, detail="Session not found.")
    return sessions[safe_id].model_dump()

@app.post("/api/probe/resolve")
def resolve_probe(req: ProbeResolveRequest):
    """Resolves an architectural fork and updates the topology."""
    safe_id = _sanitize_session_id(req.session_id)
    with _get_session_lock(safe_id):
        if safe_id not in sessions:
            raise HTTPException(status_code=404, detail="Session not found.")

        current_state = sessions[safe_id]

        # Server-side idempotency guard against multi-clicks
        probe_exists = any(p.id == req.probe_id or p.dimension == req.probe_id for p in current_state.active_probes)
        if not probe_exists:
            # Probe already resolved by a prior in-flight click; return current state cleanly
            return current_state.model_dump()

        updated_state = model_client.resolve_probe_step(
            current_state=current_state,
            probe_id=req.probe_id,
            option_id=req.option_id,
            custom_note=req.custom_note
        )
        sessions[safe_id] = updated_state
        _save_session_to_disk(updated_state)
        return updated_state.model_dump()

@app.post("/api/synthesize")
def synthesize_blueprint(req: SynthesizeRequest):
    """Compiles the crystallized state into ADR, Mermaid, and Code."""
    safe_id = _sanitize_session_id(req.session_id)
    if safe_id not in sessions:
        raise HTTPException(status_code=404, detail="Session not found.")
    
    state = sessions[safe_id]
    artifacts = BlueprintSynthesizer.generate_all(state)
    return {
        "session_id": state.session_id,
        "title": state.title,
        "convergence_pct": state.convergence_pct,
        "artifacts": artifacts
    }

class CustomNodeRequest(BaseModel):
    session_id: str = Field(..., max_length=64)
    id: str = Field(..., min_length=1, max_length=50)
    label: str = Field(..., min_length=1, max_length=80)
    tier: str = "compute"
    state_type: str = "stateless"
    latency_ms: int = Field(20, ge=0, le=60000)
    description: str = Field("", max_length=300)

    @field_validator("tier")
    @classmethod
    def check_tier(cls, v: str) -> str:
        if v not in ALLOWED_TIERS:
            raise ValueError(f"Invalid tier. Must be one of: {', '.join(sorted(ALLOWED_TIERS))}")
        return v

    @field_validator("state_type")
    @classmethod
    def check_state_type(cls, v: str) -> str:
        if v not in ALLOWED_STATE_TYPES:
            raise ValueError(f"Invalid state_type. Must be one of: {', '.join(sorted(ALLOWED_STATE_TYPES))}")
        return v

class CustomEdgeRequest(BaseModel):
    session_id: str = Field(..., max_length=64)
    source: str = Field(..., min_length=1, max_length=64)
    target: str = Field(..., min_length=1, max_length=64)
    protocol: str = Field("sync-rpc", max_length=32)
    label: str = Field("", max_length=60)
    async_flow: bool = False

@app.post("/api/node/custom")
def add_custom_node(req: CustomNodeRequest):
    safe_id = _sanitize_session_id(req.session_id)
    with _get_session_lock(safe_id):
        if safe_id not in sessions:
            raise HTTPException(status_code=404, detail="Session not found.")

        state = sessions[safe_id]
        clean_node_id = re.sub(r'[^a-zA-Z0-9_]', '_', req.id)
        if any(n.id == clean_node_id for n in state.nodes):
            raise HTTPException(status_code=400, detail="Node ID already exists.")

        new_node = Node(
            id=clean_node_id,
            label=req.label,
            tier=req.tier,
            state_type=req.state_type,
            latency_ms=req.latency_ms,
            description=req.description
        )
        state.nodes.append(new_node)
        state.version += 1
        _save_session_to_disk(state)
        return state.model_dump()

@app.post("/api/edge/custom")
def add_custom_edge(req: CustomEdgeRequest):
    safe_id = _sanitize_session_id(req.session_id)
    with _get_session_lock(safe_id):
        if safe_id not in sessions:
            raise HTTPException(status_code=404, detail="Session not found.")

        state = sessions[safe_id]
        node_ids = {n.id for n in state.nodes}
        if req.source not in node_ids or req.target not in node_ids:
            raise HTTPException(status_code=400, detail="Source or target node not found.")

        new_edge = Edge(
            source=req.source,
            target=req.target,
            protocol=req.protocol,
            label=req.label,
            async_flow=req.async_flow
        )
        state.edges.append(new_edge)
        state.version += 1
        _save_session_to_disk(state)
        return state.model_dump()

@app.post("/api/export")
def export_code(req: ExportRequest):
    """Exports generated files for all IT roles safely confined within the export directory."""
    safe_id = _sanitize_session_id(req.session_id)
    if safe_id not in sessions:
        raise HTTPException(status_code=404, detail="Session not found.")
    
    state = sessions[safe_id]
    artifacts = BlueprintSynthesizer.generate_all(state)
    
    out_dir = (EXPORT_DIR / safe_id).resolve()
    if not out_dir.is_relative_to(EXPORT_DIR):
        raise HTTPException(status_code=400, detail="Path traversal in export destination forbidden.")
    
    out_dir.mkdir(parents=True, exist_ok=True)
    all_written_files = []

    def _safe_write(filename: str, content: str):
        clean_name = Path(filename).name
        target = (out_dir / clean_name).resolve()
        if target.is_relative_to(out_dir):
            with open(target, "w", encoding="utf-8") as f:
                f.write(content)
            all_written_files.append(clean_name)

    # 1. Software Architect
    _safe_write("ARCHITECTURE.md", artifacts.get("adr_markdown", ""))

    # 2. Python Developer Scaffolding
    for fn, c in artifacts.get("code_scaffold", {}).items():
        _safe_write(fn, c)

    # 3. TypeScript Developer Scaffolding
    for fn, c in artifacts.get("typescript_scaffold", {}).items():
        _safe_write(fn, c)

    # 4. Go Developer Scaffolding
    for fn, c in artifacts.get("go_scaffold", {}).items():
        _safe_write(fn, c)

    # 5. DevOps / SRE Deliverables
    for fn, c in artifacts.get("devops_iac", {}).items():
        _safe_write(fn, c)

    # 6. SecOps / CISO Threat Model
    _safe_write("THREAT_MODEL_STRIDE.md", artifacts.get("secops_stride", ""))

    # 7. QA / Chaos Engineering
    _safe_write("test_suite.py", artifacts.get("qa_tests", ""))

    # 8. Product Manager & FinOps
    _safe_write("FINOPS_AND_SLO.md", artifacts.get("finops_slo", ""))

    return {
        "status": "success",
        "exported_path": str(out_dir),
        "files": all_written_files
    }

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8000)
