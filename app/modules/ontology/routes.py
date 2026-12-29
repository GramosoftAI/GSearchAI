"""Ontology routes - API for managing the knowledge schema"""

from fastapi import APIRouter, Depends, Request
from typing import List
from app.core.observability import extract_traceparent, safe_span_update, stage_span, workflow_trace
from ..knowledge_bases.routes import get_tenant_and_user
from ...utils.formatters import format_success, format_error
from . import schemas, service

router = APIRouter(prefix="/api/v1/ontology", tags=["Ontology"])

@router.post("/classes", response_model=dict)
async def create_ontology_class(request: Request, data: schemas.OntologyClassCreate):
    """Define a valid entity type in the ontology"""
    import uuid
    from app.core.llm.deepinfra_runtime import build_trusted_privacy_context, privacy_request_context

    tenant_id, user_id = get_tenant_and_user(request)
    req_id = request.headers.get("X-Request-ID") or f"ont-{uuid.uuid4().hex}"
    pgw_ctx = build_trusted_privacy_context(
        request_id=req_id,
        tenant_id=str(tenant_id),
        user_id=str(user_id) if user_id is not None else None,
        session_id=f"ontology-{tenant_id}",
        agent_id=f"ontology-{tenant_id}",
        source_module="ontology",
        purpose="ontology_class_embedding",
    )
    svc = service.OntologyService(str(tenant_id))
    corr = extract_traceparent(dict(request.headers))
    async with workflow_trace(
        name="ontology_create_class",
        module="ontology",
        entry_point="http_ontology",
        tenant_id=str(tenant_id),
        user_id=str(user_id) if user_id is not None else "system",
        agent_id=f"ontology-{tenant_id}",
        session_id=f"ontology-{tenant_id}",
        request_id=req_id,
        correlation=corr,
        input={"class_name": data.name},
        omit_content=True,
    ) as obs:
        with privacy_request_context(pgw_ctx):
            result = await svc.create_class(data, privacy_context=pgw_ctx)
        obs.set_output({"success": bool(result.get("success")), "name": result.get("name")})
    return format_success(result, meta={"message": f"Class {result['name']} defined"})

@router.post("/relations", response_model=dict)
async def create_ontology_relation(request: Request, data: schemas.OntologyRelationCreate):
    """Define a valid relationship type in the ontology"""
    tenant_id, _ = get_tenant_and_user(request)
    svc = service.OntologyService(str(tenant_id))
    result = await svc.create_relation(data)
    return format_success(result, meta={"message": f"Relation {result['name']} defined"})

@router.get("", response_model=dict)
async def get_ontology(request: Request):
    """Retrieve the current ontology schema"""
    tenant_id, _ = get_tenant_and_user(request)
    svc = service.OntologyService(str(tenant_id))
    result = await svc.get_ontology()
    return format_success(result)

from fastapi import UploadFile, File, Form
@router.post("/upload", response_model=dict)
async def upload_ontology(request: Request, file: UploadFile = File(...), format: str = Form("xml")):
    """Upload an RDF/OWL/TTL file to define the Knowledge Base's strict ontology"""
    tenant_id, user_id = get_tenant_and_user(request)
    svc = service.OntologyService(str(tenant_id))
    
    content = await file.read()
    if not content:
        return format_error("Empty file provided")
        
    corr = extract_traceparent(dict(request.headers))
    async with workflow_trace(
        name="ontology_upload",
        module="ontology",
        entry_point="http_ontology",
        tenant_id=str(tenant_id),
        user_id=str(user_id) if user_id is not None else "system",
        agent_id=f"ontology-{tenant_id}",
        session_id=f"ontology-{tenant_id}",
        correlation=corr,
        input={"format": format, "byte_count": len(content)},
        omit_content=True,
    ) as obs:
        result = await svc.upload_ontology_file(content, format=format)
        obs.set_output({"classes_synced": result.get("classes_synced", 0), "relations_synced": result.get("relations_synced", 0)})
    return format_success(result, meta={"message": "Ontology file processed successfully"})