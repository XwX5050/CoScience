"""Aggregate /api/v1 routers.

Domain routers live in sibling modules; this module only wires them together so
``main.py`` keeps importing the same ``api_router`` entry point.
"""

from __future__ import annotations

from fastapi import APIRouter

from . import (
    conversations,
    documents,
    evidence,
    materials,
    merge,
    projects,
    tags,
    tasks,
    templates,
    userdata,
)

router = APIRouter()
router.include_router(projects.router)
router.include_router(materials.router)
router.include_router(templates.router)
router.include_router(tags.router)
router.include_router(merge.router)
router.include_router(documents.router)
router.include_router(evidence.router)
router.include_router(conversations.router)
router.include_router(userdata.router)
router.include_router(tasks.router)

api_router = router
