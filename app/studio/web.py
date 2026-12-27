from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, field_validator

from ..config import SETTINGS
from ..logging_utils import setup_logging
from ..media_runtime import runtime_status
from .core import VideoStudio


# Request/Response models for validation
class ProjectCreateRequest(BaseModel):
    """Request model for creating a new project."""

    name: str = Field(..., min_length=1, max_length=100, description="Project name")
    template: str | None = Field(None, description="Template to use")
    path: str | None = Field(None, description="Custom project path")

    @field_validator("name")
    @classmethod
    def validate_name(cls, v):
        """Validate project name contains only safe characters."""
        import re

        if not re.match(r"^[a-zA-Z0-9_\-\s]+$", v):
            raise ValueError(
                "Project name can only contain letters, numbers, spaces, hyphens, and underscores"
            )
        return v.strip()


class ProjectResponse(BaseModel):
    """Response model for project data."""

    name: str
    path: str
    templates: list[str]
    config: dict


class HealthResponse(BaseModel):
    """Response model for health check."""

    status: str
    timestamp: str
    version: str
    checks: dict
    workspace_path: str
    supported_formats: list[str]


setup_logging(SETTINGS.log_level)
logger = logging.getLogger(__name__)

app = FastAPI(
    title="ai-video legacy project shell",
    version="0.2.0",
    description="Legacy project shell. The accepted composition path is the local ai-video CLI.",
    docs_url="/docs",
    redoc_url="/redoc",
)

# This legacy interface is not the new production editor. Keep it loopback-only.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000", "http://localhost:8080"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

studio = VideoStudio()


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    """Handle HTTP exceptions with proper logging."""
    logger.warning(f"HTTP {exc.status_code} error on {request.url}: {exc.detail}")
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "error": exc.detail,
            "status_code": exc.status_code,
            "timestamp": datetime.now().isoformat(),
            "path": str(request.url.path),
        },
    )


@app.exception_handler(Exception)
async def general_exception_handler(request: Request, exc: Exception):
    """Handle general exceptions with proper logging."""
    logger.error(f"Unhandled exception on {request.url}: {exc}", exc_info=True)
    return JSONResponse(
        status_code=500,
        content={
            "error": "Internal server error",
            "status_code": 500,
            "timestamp": datetime.now().isoformat(),
            "path": str(request.url.path),
        },
    )


app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")


@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    """Serve the legacy project interface, not the new composition editor."""
    return templates.TemplateResponse(request=request, name="index.html")


@app.get("/api/projects")
async def get_projects():
    projects = studio.get_projects()
    return JSONResponse(
        [
            {
                "name": p.name,
                "path": str(p.path),
                "templates": p.templates,
                "editors": p.editors,
                "generators": p.generators,
                "workflows": p.workflows,
                "config": p.config,
            }
            for p in projects
        ]
    )


@app.post("/api/projects", response_model=ProjectResponse)
async def create_project(project_data: ProjectCreateRequest):
    try:
        project = studio.create_project(
            name=project_data.name,
            template=project_data.template,
            path=Path(project_data.path) if project_data.path else None,
        )
        return ProjectResponse(
            name=project.name,
            path=str(project.path),
            templates=project.templates,
            config=project.config,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.error(f"Failed to create project: {e}")
        raise HTTPException(status_code=500, detail="Failed to create project") from e


@app.get("/api/templates")
async def get_templates():
    return JSONResponse(studio.get_available_templates())


@app.get("/api/plugins")
async def get_plugins():
    return JSONResponse(
        [
            {"name": p.name, "version": p.version, "capabilities": p.get_capabilities()}
            for p in studio.get_plugins()
        ]
    )


@app.get("/api/capabilities")
async def get_capabilities():
    return JSONResponse(studio.get_capabilities())


@app.get("/health")
def health_check():
    """Tool readiness, not a completed render or a static capability-table test."""
    workspace_accessible = studio.workspace_path.is_dir()
    media = runtime_status()
    ready = workspace_accessible and media["tools_ready"]
    return JSONResponse(
        {
            "status": "healthy" if ready else "unhealthy",
            "timestamp": datetime.now().isoformat(),
            "version": "0.2.0",
            "checks": {
                "workspace_accessible": workspace_accessible,
                "video_processing_available": media["tools_ready"],
                "media": media,
            },
            "workspace_path": str(studio.workspace_path),
            "supported_formats": [".mp4"] if ready else [],
            "scope": "Composition tools ready; use a validated receipt for render acceptance.",
        },
        status_code=200 if ready else 503,
    )


@app.get("/api/info")
async def get_studio_info():
    return JSONResponse(
        {
            "workspace": str(studio.workspace_path),
            "projects_count": len(studio.get_projects()),
            "plugins_count": len(studio.get_plugins()),
            "templates_count": len(studio.get_available_templates()),
            "capabilities": studio.get_capabilities(),
        }
    )


def create_static_dirs():
    static_dir = Path(__file__).parent / "static"
    templates_dir = Path(__file__).parent / "templates"
    static_dir.mkdir(exist_ok=True)
    templates_dir.mkdir(exist_ok=True)


def main():
    """Run the legacy loopback web server; do not expose it to a network."""
    if SETTINGS.fastapi_host not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("The legacy project shell is loopback-only.")
    create_static_dirs()
    import uvicorn

    uvicorn.run(
        "app.studio.web:app", host=SETTINGS.fastapi_host, port=SETTINGS.fastapi_port, reload=True
    )


if __name__ == "__main__":
    main()
