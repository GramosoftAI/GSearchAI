from typing import Optional, List, Dict, Any
from sqlalchemy import select, and_, or_, func, text
from uuid import UUID
"""REST routes for Knowledge Base CRUD and document ingestion"""

import os
import asyncio
import httpx
import urllib.parse

from fastapi import APIRouter, Request, HTTPException, status, BackgroundTasks, Depends

from sqlalchemy.ext.asyncio import AsyncSession

import logging

import uuid

from fastapi.responses import RedirectResponse, HTMLResponse
from .models import DatabaseConnection

from .service import KnowledgeBaseService

from . import schemas

from ...core.config import get_settings
from ...core.database import AsyncSessionLocal
from ...core.observability import (
    capture_trace_correlation,
    extract_traceparent,
    safe_span_update,
    sanitize_source_label,
    stage_span,
    workflow_trace,
)

from ...utils.formatters import format_error, format_success
from app.modules.connectors.google.auth import GMAIL_OAUTH_SCOPES, DRIVE_OAUTH_SCOPES



logger = logging.getLogger(__name__)



router = APIRouter(prefix="/api/v1/knowledge-bases", tags=["knowledge-bases"])





# ============================================================================

# REQUEST CONTEXT HELPERS

# ============================================================================





def get_tenant_and_user(request: Request) -> tuple[str, str]:

    """

    Extract tenant_id and user_id from request context (set by middleware).



    CRITICAL: These are injected by TenantContextMiddleware.

    Never trust values from request body or query params.



    Returns:

        Tuple of (tenant_id, user_id)



    Raises:

        HTTPException if not found in request state

    """

    tenant_id = getattr(request.state, "tenant_id", None)

    user_id = getattr(request.state, "user_id", None)



    if not tenant_id or not user_id:

        logger.error("Missing tenant_id or user_id in request state")

        raise HTTPException(status_code=401, detail="Unauthorized")



    return str(tenant_id), str(user_id)


def require_gmail_enabled():
    """
    Dependency ensuring Gmail connector is explicitly enabled via feature flag.
    Returns 404 with generic message if disabled.
    """
    if not getattr(get_settings(), "enable_gmail_connector", False):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Gmail connector is not available"
        )






# ============================================================================

# ENDPOINTS

# ============================================================================





@router.post(

    "",

    response_model=dict,

    status_code=status.HTTP_200_OK,

    summary="Create Knowledge Base",

    description="Create a new knowledge base for an agent",

)

async def create_kb(

    request: Request,

    kb_request: schemas.KBCreate,

) -> dict:

    """

    Create a new knowledge base linked to an agent.



    Creates KB in BOTH:

    1. PostgreSQL (metadata storage)

    2. Neo4j (graph node for chunk relationships)



    TRANSACTION SAFETY:

    - If either database fails, entire operation is rolled back

    - No orphaned nodes or records



    Args:

        request: FastAPI request (contains tenant_id in state)

        kb_request: KBCreate schema with name, agent_id, description



    Returns:

        JSON response with created KB



    Raises:

        HTTPException 401: Not authenticated

        HTTPException 400: Invalid request

        HTTPException 500: Database error

    """

    try:

        tenant_id, user_id = get_tenant_and_user(request)



        async with AsyncSessionLocal() as db:

            service = KnowledgeBaseService(db, tenant_id)

            result = await service.create_knowledge_base(user_id, kb_request)



            if not result.get("success"):

                error_msg = result.get("error", "Unknown error")

                status_code = result.get("status_code", 400)

                raise HTTPException(status_code=status_code, detail=error_msg)



            return result



    except HTTPException:

        raise

    except Exception as e:
        logger.error(f"Create KB endpoint error: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get(
    "/agent/{agent_id}",
    response_model=dict,
    summary="List Knowledge Bases for Agent (alias)",
)
@router.get(
    "/agents/{agent_id}",
    response_model=dict,
    summary="List Knowledge Bases for Agent",
    description="List all knowledge bases for a specific agent",
)
async def list_agent_kbs(

    request: Request,
    agent_id: str,
    limit: int = 50,
    offset: int = 0,
) -> dict:
    """
    List knowledge bases for a specific agent.
    """
    logger.info(f"[KB_DEBUG] list_agent_kbs HIT! agent_id={agent_id}")
    try:
        tenant_id, user_id = get_tenant_and_user(request)

        if limit < 1 or limit > 1000:
            limit = 50
        if offset < 0:
            offset = 0

        async with AsyncSessionLocal() as db:
            from ..auth.models import User
            from ..agents.models import Agent

            caller_user = await db.get(User, uuid.UUID(user_id)) if user_id else None
            is_admin = bool(caller_user and (caller_user.is_admin or getattr(caller_user, "role", "") == "admin"))

            if not is_admin and user_id:
                target_agent = await db.scalar(
                    select(Agent).where(
                        and_(
                            Agent.id == uuid.UUID(agent_id),
                            Agent.tenant_id == uuid.UUID(tenant_id),
                            Agent.user_id == uuid.UUID(user_id),
                            Agent.is_active == True,
                        )
                    )
                )
                if not target_agent:
                    raise HTTPException(status_code=404, detail="Agent not found")

            service = KnowledgeBaseService(db, tenant_id)
            result = await service.list_kbs_by_agent(
                agent_id, limit=limit, offset=offset
            )

            if not result.get("success"):
                raise HTTPException(status_code=500, detail=result.get("error"))

            return result

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"List agent KBs endpoint error: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")



@router.get(
    "/users/{user_id}",
    response_model=dict,
    summary="List Knowledge Bases for User",
    description="List all knowledge bases uploaded by a specific user with optional date and agent filters",
)
async def list_user_kbs(
    request: Request,
    user_id: str,
    date: Optional[str] = None,
    agent_id: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
) -> dict:
    try:
        tenant_id, user_id = get_tenant_and_user(request)

        if limit < 1 or limit > 1000:
            limit = 50
        if offset < 0:
            offset = 0

        async with AsyncSessionLocal() as db:
            from ..auth.models import User
            from ..agents.models import Agent

            caller_user = await db.get(User, uuid.UUID(user_id)) if user_id else None
            is_admin = bool(caller_user and (caller_user.is_admin or getattr(caller_user, "role", "") == "admin"))

            if not is_admin and user_id:
                target_agent = await db.scalar(
                    select(Agent).where(
                        and_(
                            Agent.id == uuid.UUID(agent_id),
                            Agent.tenant_id == uuid.UUID(tenant_id),
                            Agent.user_id == uuid.UUID(user_id),
                            Agent.is_active == True,
                        )
                    )
                )
                if not target_agent:
                    raise HTTPException(status_code=404, detail="Agent not found")

            service = KnowledgeBaseService(db, tenant_id)
            result = await service.list_kbs_by_user(
                user_id=user_id,
                date=date,
                agent_id=agent_id,
                limit=limit,
                offset=offset,
            )

            if not result.get("success"):
                error_msg = result.get("error", "Unknown error")
                status_code = result.get("status_code", 400)
                raise HTTPException(status_code=status_code, detail=error_msg)

            return result

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"List user KBs endpoint error: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")



@router.get(
    "/{kb_id}",
    response_model=dict,
    summary="Get Knowledge Base",
    description="Get a knowledge base by ID",
)
async def get_kb(request: Request, kb_id: str) -> dict:
    logger.info(f"[KB_DEBUG] get_kb HIT! kb_id={kb_id}")



    """

    Get a knowledge base by ID.



    Args:

        request: FastAPI request

        kb_id: KB UUID



    Returns:

        JSON response with KB details



    Raises:

        HTTPException 401: Not authenticated

        HTTPException 404: KB not found

        HTTPException 500: Database error

    """

    try:

        tenant_id, _ = get_tenant_and_user(request)



        async with AsyncSessionLocal() as db:

            service = KnowledgeBaseService(db, tenant_id)

            result = await service.get_kb(kb_id)



            if not result.get("success"):

                error_msg = result.get("error", "Unknown error")

                status_code = result.get("status_code", 404)

                raise HTTPException(status_code=status_code, detail=error_msg)



            return result



    except HTTPException:

        raise

    except Exception as e:

        logger.error(f"Get KB endpoint error: {e}")

        raise HTTPException(status_code=500, detail="Internal server error")





@router.get(

    "",

    response_model=dict,

    summary="List Knowledge Bases",

    description="List all knowledge bases for the tenant",

)

async def list_kbs(request: Request, limit: int = 50, offset: int = 0) -> dict:

    """

    List all knowledge bases for the tenant with pagination.



    Args:

        request: FastAPI request

        limit: Max results (default 50)

        offset: Pagination offset (default 0)



    Returns:

        JSON response with KBs list



    Raises:

        HTTPException 401: Not authenticated

        HTTPException 500: Database error

    """

    try:

        tenant_id, user_id = get_tenant_and_user(request)



        # Validate pagination

        if limit < 1 or limit > 1000:

            limit = 50

        if offset < 0:

            offset = 0



        async with AsyncSessionLocal() as db:

            from ..auth.models import User

            caller_user = await db.get(User, uuid.UUID(user_id)) if user_id else None

            is_admin = bool(caller_user and (caller_user.is_admin or getattr(caller_user, "role", "") == "admin"))

            scoped_user_id = None if is_admin else user_id



            service = KnowledgeBaseService(db, tenant_id)

            result = await service.list_kbs(limit=limit, offset=offset, user_id=scoped_user_id)



            if not result.get("success"):

                raise HTTPException(status_code=500, detail=result.get("error"))



            return result



    except HTTPException:

        raise

    except Exception as e:

        logger.error(f"List KBs endpoint error: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post(
    "/{kb_id}/ingest",

    response_model=dict,

    summary="Ingest Document",

    description="Upload and ingest a document into a knowledge base",

)

async def ingest_document(

    request: Request,

    kb_id: str,

    body: dict,  # {"document_text": "..."}

) -> dict:

    """

    Ingest a document into a knowledge base.



    PROCESS:

    1. Validate KB exists

    2. Split text into chunks (500-1000 tokens, overlap)

    3. Generate embeddings for each chunk

    4. Store chunks in Neo4j

    5. Create ChunkChunk(NEXT) relationships



    Args:

        request: FastAPI request

        kb_id: KB UUID

        body: Request body with "document_text" field



    Returns:

        JSON response with chunks created count



    Raises:

        HTTPException 401: Not authenticated

        HTTPException 404: KB not found

        HTTPException 400: Invalid request

        HTTPException 500: Database error

    """

    try:

        tenant_id, user_id = get_tenant_and_user(request)



        # Extract document text and optional source

        document_text = body.get("document_text", "").strip()

        source = body.get("source", "text").strip()

        if not document_text:

            raise HTTPException(status_code=400, detail="document_text is required")


        corr = extract_traceparent(dict(request.headers))
        async with workflow_trace(
            name="kb_ingest_document",
            module="knowledge_bases",
            entry_point="http_kb_ingest",
            tenant_id=str(tenant_id),
            user_id=str(user_id) if user_id is not None else "system",
            session_id=f"ingestion-{kb_id}",
            request_id=request.headers.get("X-Request-ID"),
            correlation=corr,
            input={"kb_id": kb_id, "source": sanitize_source_label(source), "char_count": len(document_text)},
            metadata={"kb_id": kb_id},
            omit_content=True,
        ) as obs:
            async with AsyncSessionLocal() as db:

                service = KnowledgeBaseService(db, tenant_id)

                result = await service.ingest_document(kb_id, document_text, source=source)



                if not result.get("success"):

                    error_msg = result.get("error", "Unknown error")

                    status_code = result.get("status_code", 400)

                    raise HTTPException(status_code=status_code, detail=error_msg)

                obs.set_output({"success": True, "chunks_created": (result.get("data") or {}).get("chunks_created", 0)})
                return result



    except HTTPException:

        raise

    except Exception as e:

        logger.error(f"Ingest document endpoint error: {e}")

        raise HTTPException(status_code=500, detail="Internal server error")





from fastapi import UploadFile, File



@router.post(

    "/{kb_id}/ingest/file",

    response_model=dict,

    summary="Ingest Document File",

    description="Upload and ingest a PDF, Excel (.xlsx, .xls) or CSV (.csv) file into the knowledge base.",

)

async def ingest_file(

    request: Request,

    kb_id: str,

    file: UploadFile = File(...),

) -> dict:

    """

    Ingest a document file (PDF, Excel, or CSV) into a knowledge base.

    """

    try:

        tenant_id, user_id = get_tenant_and_user(request)

        filename = file.filename.lower()

        # Read file content
        content = await file.read()
        corr = extract_traceparent(dict(request.headers))
        async with workflow_trace(
            name="kb_ingest_file",
            module="knowledge_bases",
            entry_point="http_kb_upload",
            tenant_id=str(tenant_id),
            user_id=str(user_id) if user_id is not None else "system",
            session_id=f"ingestion-{kb_id}",
            request_id=request.headers.get("X-Request-ID"),
            correlation=corr,
            input={"kb_id": kb_id, "filename": sanitize_source_label(file.filename), "byte_count": len(content)},
            metadata={"kb_id": kb_id},
            omit_content=True,
        ) as obs:
            res = await _ingest_file_impl(kb_id, tenant_id, file, filename, content)
            res_data = res.get("data") if isinstance(res, dict) else {}
            obs.set_output(
                {
                    "success": bool(res.get("success")) if isinstance(res, dict) else True,
                    "chunks_created": (res_data or {}).get("chunks_created", 0) if isinstance(res_data, dict) else 0,
                }
            )
            return res

    except HTTPException:

        raise

    except Exception as e:

        logger.error(f"Ingest file endpoint error: {e}")

        raise HTTPException(status_code=500, detail=f"Internal server error: {str(e)}")


async def _ingest_file_impl(
    kb_id: str,
    tenant_id: str,
    file: UploadFile,
    filename: str,
    content: bytes,
) -> dict:
        
        # Calculate file hash
        import hashlib
        import uuid
        file_hash = hashlib.sha256(content).hexdigest()

        # Check database for duplicate hash
        async with AsyncSessionLocal() as db:
            from sqlalchemy import select
            from .models import KnowledgeBase
            stmt = select(KnowledgeBase).where(
                KnowledgeBase.tenant_id == uuid.UUID(tenant_id),
                KnowledgeBase.file_hash == file_hash,
                KnowledgeBase.is_active == True
            )
            res = await db.execute(stmt)
            existing_kb = res.scalars().first()
            if existing_kb:
                logger.info(f"Duplicate file hash detected in ingest_file for tenant {tenant_id}: {file.filename} (Hash: {file_hash}). Rejecting upload.")
                raise HTTPException(
                    status_code=400,
                    detail="File already uploaded. Duplicates are not allowed."
                )

        # 1. Store in S3 and check for duplicates
        from ...core.s3 import S3StorageService
        s3_service = S3StorageService()
        await s3_service.store_file_if_not_duplicate(str(tenant_id), file.filename, content)

        from ..file_supporter import ALLOWED_UPLOAD_EXTENSIONS, SUPPORTED_EXTENSIONS, prepare_for_pdf_pipeline, ConversionError
        import tempfile
        import shutil
        from pathlib import Path
        
        # 2. Route based on file extension
        if filename.endswith(SUPPORTED_EXTENSIONS) or filename.endswith(".pdf"):
            ext = filename.lower().split('.')[-1] if '.' in filename else ''
            
            document_text = None
            converted_to_pdf = False
            
            if ext == "docx":
                try:
                    from ...core.docx_extractor import DocxExtractor
                    logger.info(f"Attempting native DOCX extraction for {filename}")
                    document_text = await DocxExtractor.extract(content, filename)
                except Exception as e:
                    logger.error(f"Native DOCX extraction failed for {filename}, falling back to LibreOffice: {e}")
                    document_text = None # Force fallback
                    
            if document_text is None:
                temp_dir = tempfile.mkdtemp(prefix="doc_convert_")
                try:
                    temp_upload_path = Path(temp_dir) / file.filename
                    temp_upload_path.write_bytes(content)
                    
                    try:
                        pdf_path = await prepare_for_pdf_pipeline(str(temp_upload_path), temp_dir)
                        pdf_content = Path(pdf_path).read_bytes()
                    except ConversionError as ce:
                        logger.error(f"Document conversion failed: {ce}")
                        raise HTTPException(status_code=422, detail=str(ce))
    
                    # Extract PDF using PDFExtractor (Gdocz primary + pdfplumber fallback)
                    from ...core.pdf_extractor import PDFExtractor
                    try:
                        document_text = await PDFExtractor.extract(
                            pdf_bytes=pdf_content,
                            filename=Path(pdf_path).name,
                            tenant_id=tenant_id,
                        )
                    except ValueError as e:
                        raise HTTPException(status_code=400, detail=str(e))
                    except Exception as e:
                        logger.error(f"PDF extraction failed: {e}")
                        raise HTTPException(
                            status_code=400,
                            detail=f"Failed to extract text from document: {str(e)}",
                        )
                finally:
                    shutil.rmtree(temp_dir, ignore_errors=True)
            
            if document_text is None or not document_text.strip():
                raise HTTPException(
                    status_code=400,
                    detail="Could not extract any text from the document",
                )



            # Store parsed content in S3
            parsed_url = None
            try:
                is_html = getattr(document_text, "is_html", False)
                is_markdown = getattr(document_text, "is_markdown", False)
                raw_content = getattr(document_text, "raw_content", getattr(document_text, "raw_html", document_text))
                if is_markdown:
                    content_type = "text/markdown"
                elif is_html:
                    content_type = "text/html"
                else:
                    content_type = "text/plain"

                parsed_url = s3_service.store_parsed_content(
                    tenant_id=str(tenant_id),
                    kb_id=str(kb_id),
                    content=raw_content,
                    content_type=content_type
                )
            except Exception as e:
                logger.error(f"Failed to store parsed content in S3: {e}")

            # Ingest standard document text

            async with AsyncSessionLocal() as db:

                service = KnowledgeBaseService(db, tenant_id)
                await service.clear_kb_contents(kb_id)
                s3_url = s3_service.get_s3_url(str(tenant_id), file.filename)

                result = await service.ingest_document(
                    kb_id, 
                    document_text, 
                    s3_path=s3_url,
                    parsed_path=parsed_url
                )



                if not result.get("success"):

                    error_msg = result.get("error", "Unknown error")

                    status_code = result.get("status_code", 400)

                    raise HTTPException(status_code=status_code, detail=error_msg)

                # Set file_hash and description on the KnowledgeBase
                from sqlalchemy import update
                method = getattr(document_text, "extraction_method", "gdocz")
                display_method = "Gdocz" if method.lower() == "gdocz" else "pdfplumber"
                
                if filename.endswith(SUPPORTED_EXTENSIONS) and not filename.endswith(".pdf"):
                    kb_description = f"Automated upload source (Converted from {Path(filename).suffix}, {display_method} extraction)"
                else:
                    kb_description = f"Automated PDF upload source ({display_method} extraction)"
                    
                await db.execute(
                    update(KnowledgeBase)
                    .where(KnowledgeBase.id == uuid.UUID(kb_id))
                    .values(file_hash=file_hash, description=kb_description)
                )
                await db.commit()

                return result



        elif filename.endswith((".xlsx", ".xls", ".csv")):
            import tempfile
            import os
            from app.core.parquet_ingester import ParquetIngester
            
            # Write bytes to temp file so ParquetIngester can read it
            temp_fd, temp_path = tempfile.mkstemp(suffix=os.path.splitext(filename)[1])
            try:
                with os.fdopen(temp_fd, 'wb') as f:
                    f.write(content)
                    
                dataset_name = os.path.splitext(filename)[0]
                output_path, categorical_registry, schema_registry = ParquetIngester.ingest_to_parquet(temp_path, dataset_name=dataset_name)
                
                async with AsyncSessionLocal() as db:
                    from sqlalchemy import update
                    await db.execute(
                        update(KnowledgeBase)
                        .where(KnowledgeBase.id == uuid.UUID(kb_id))
                        # Save dataset_name to parsed_path so query engine can retrieve active file
                        # Save description to "excel_parquet" to route queries
                        .values(file_hash=file_hash, parsed_path=dataset_name, description="excel_parquet", categorical_values=categorical_registry, dataset_schema=schema_registry)
                    )
                    await db.commit()
                    
                return {"success": True, "message": "Successfully ingested into memory-safe Parquet pipeline."}
                
            finally:
                if os.path.exists(temp_path):
                    os.remove(temp_path)

        else:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported file format. Supported extensions: {', '.join(ALLOWED_UPLOAD_EXTENSIONS)}"
            )





@router.post(

    "/{kb_id}/ingest/pdf",

    response_model=dict,

    summary="Ingest PDF Document (Alias/Legacy)",

    description="Unified upload endpoint wrapper supporting PDF, Excel, and CSV under the legacy path.",

)

async def ingest_pdf(

    request: Request,

    kb_id: str,

    file: UploadFile = File(...),

) -> dict:

    """

    Unified PDF legacy route wrapper to support Excel/CSV uploaded through the existing PDF interface.

    """

    return await ingest_file(request=request, kb_id=kb_id, file=file)





@router.post(

    "/{kb_id}/ingest/url",

    response_model=dict,

    summary="Ingest URL Content",

    description="Crawl a URL and ingest its content into the knowledge base. Uses Gcrawl API with BeautifulSoup fallback.",

)

async def ingest_url(

    request: Request,

    kb_id: str,

    ingest_request: schemas.KBURLIngest,

) -> dict:

    """

    Ingest content from a URL into a knowledge base.



    STRATEGY:

    1. Scrape content using ScraperService (Gcrawl + BS4 fallback)

    2. Normalize multiple pages if crawl_type is 'all'

    3. Ingest each page's content into the KB

    """

    try:

        tenant_id, user_id = get_tenant_and_user(request)
        corr = extract_traceparent(dict(request.headers))
        async with workflow_trace(
            name="kb_ingest_url",
            module="knowledge_bases",
            entry_point="http_kb_url",
            tenant_id=str(tenant_id),
            user_id=str(user_id) if user_id is not None else "system",
            session_id=f"ingestion-{kb_id}",
            request_id=request.headers.get("X-Request-ID"),
            correlation=corr,
            input={
                "kb_id": kb_id,
                "url": sanitize_source_label(ingest_request.url),
                "crawl_type": ingest_request.crawl_type,
            },
            metadata={"kb_id": kb_id, "crawl_type": ingest_request.crawl_type},
            omit_content=True,
        ) as obs:

            from .services.scraper_service import ScraperService

            # 1. Scrape content

            documents = await ScraperService.extract_website_content(

                url=ingest_request.url,

                crawl_type=ingest_request.crawl_type,

                proxy_mode=ingest_request.proxy_mode

            )



            if not documents:

                raise HTTPException(

                    status_code=400,

                    detail="Could not extract any content from the provided URL"

                )



            async with AsyncSessionLocal() as db:

                service = KnowledgeBaseService(db, tenant_id)



                total_chunks = 0

                results = []



                # 2. Ingest each document

                for doc in documents:

                    # Prepare document text with source header

                    content = doc["content"]

                    if len(documents) > 1:

                        content = f"# SOURCE: {doc['source']}\n\n{content}"



                    ingest_result = await service.ingest_document(kb_id, content, source=doc["source"])



                    if ingest_result.get("success"):

                        total_chunks += ingest_result["data"]["chunks_created"]

                        results.append({

                            "source": doc["source"],

                            "chunks": ingest_result["data"]["chunks_created"]

                        })



                if not results:

                    raise HTTPException(status_code=500, detail="Failed to ingest any content")

                obs.set_output({"total_pages": len(results), "total_chunks_created": total_chunks})

                return format_success(

                    {

                        "kb_id": kb_id,

                        "total_pages": len(results),

                        "total_chunks_created": total_chunks,

                        "details": results

                    },

                    meta={"message": f"Successfully ingested {len(results)} pages from {ingest_request.url}"}

                )



    except HTTPException:

        raise

    except Exception as e:

        logger.error(f"URL ingestion endpoint error: {e}")

        raise HTTPException(status_code=500, detail=f"Internal server error: {str(e)}")







@router.delete(

    "/{kb_id}",

    response_model=dict,

    summary="Delete Knowledge Base",

    description="Delete a knowledge base and all its chunks",

)

async def delete_kb(request: Request, kb_id: str) -> dict:
    """
    Delete a knowledge base.

    Deletes KB from BOTH:
    1. Neo4j (KB node + cascade chunks)
    2. PostgreSQL (soft-delete)

    Args:
        request: FastAPI request
        kb_id: KB UUID

    Returns:
        JSON response with deletion confirmation

    Raises:
        HTTPException 401: Not authenticated
        HTTPException 404: KB not found
        HTTPException 500: Database error
    """
    try:
        tenant_id, user_id = get_tenant_and_user(request)

        async with AsyncSessionLocal() as db:
            service = KnowledgeBaseService(db, tenant_id)
            result = await service.delete_kb(kb_id, user_id=user_id)



            if not result.get("success"):

                error_msg = result.get("error", "Unknown error")

                status_code = result.get("status_code", 404)

                raise HTTPException(status_code=status_code, detail=error_msg)



            return result



    except HTTPException:

        raise

    except Exception as e:

        logger.error(f"Delete KB endpoint error: {e}")

        raise HTTPException(status_code=500, detail="Internal server error")

@router.delete(
    "/agent/{agent_id}/integration/{integration_type}",
    response_model=dict,
    status_code=status.HTTP_200_OK,
    summary="Disconnect Agent Integration",
    description="Deletes all knowledge bases for a specific agent that match the integration type.",
)
async def disconnect_agent_integration(request: Request, agent_id: str, integration_type: str) -> dict:
    try:
        tenant_id, user_id = get_tenant_and_user(request)
        
        valid_integrations = ["google_drive", "sharepoint", "gmail", "outlook", "onedrive"]
        if integration_type not in valid_integrations:
            raise HTTPException(status_code=400, detail=f"Invalid integration type. Must be one of {valid_integrations}")
        if integration_type == "gmail":
            require_gmail_enabled()

        async with AsyncSessionLocal() as db:
            service = KnowledgeBaseService(db, tenant_id)
            result = await service.disconnect_agent_integration(agent_id, integration_type, user_id=user_id)
            return result

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Disconnect Integration endpoint error: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")


# ============================================================================

# NATIVE DATABASE CONNECTOR ENDPOINTS

# ============================================================================



@router.post(

    "/{kb_id}/database-connection",

    response_model=dict,

    status_code=status.HTTP_200_OK,

    summary="Register Database Connection",

    description="Register and validate an external/local database connection config for this KB"

)

async def register_db_connection(

    request: Request,

    kb_id: str,

    db_request: schemas.DatabaseConnectionRegister

) -> dict:

    try:

        tenant_id, _ = get_tenant_and_user(request)



        async with AsyncSessionLocal() as db:

            service = KnowledgeBaseService(db, tenant_id)

            result = await service.register_database_connection(kb_id, db_request)



            if not result.get("success"):

                raise HTTPException(status_code=400, detail=result.get("error"))



            return result

    except HTTPException:

        raise

    except Exception as e:

        logger.error(f"Error in register_db_connection: {e}")

        raise HTTPException(status_code=500, detail=f"Internal server error: {str(e)}")





@router.get(

    "/{kb_id}/database-schema",

    response_model=dict,

    status_code=status.HTTP_200_OK,

    summary="Discover Database Schema",

    description="Introspect the registered database tables for this KB"

)

async def discover_db_schema(request: Request, kb_id: str) -> dict:

    try:

        tenant_id, _ = get_tenant_and_user(request)



        async with AsyncSessionLocal() as db:

            service = KnowledgeBaseService(db, tenant_id)

            result = await service.discover_database_schema(kb_id)



            if not result.get("success"):

                raise HTTPException(status_code=400, detail=result.get("error"))



            return result

    except HTTPException:

        raise

    except Exception as e:

        logger.error(f"Error in discover_db_schema: {e}")

        raise HTTPException(status_code=500, detail=f"Internal server error: {str(e)}")





@router.post(

    "/{kb_id}/sync-database",

    response_model=dict,

    status_code=status.HTTP_200_OK,

    summary="Synchronize Database to Graph",

    description="Introspect tables, transform rows into Chunk nodes, generate embeddings, and load them into Neo4j"

)

async def sync_db_to_graph(request: Request, kb_id: str) -> dict:

    try:

        tenant_id, _ = get_tenant_and_user(request)



        async with AsyncSessionLocal() as db:

            service = KnowledgeBaseService(db, tenant_id)

            result = await service.sync_database_source(kb_id)



            if not result.get("success"):

                raise HTTPException(status_code=400, detail=result.get("error"))



            return result

    except HTTPException:

        raise

    except Exception as e:

        logger.error(f"Error in sync_db_to_graph: {e}")

        raise HTTPException(status_code=500, detail=f"Internal server error: {str(e)}")



@router.get("/{agent_id}/list_knowledge_bases")

async def list_knowledge_bases(request: Request, agent_id: str) -> dict:

    try:

        tenant_id, _ = get_tenant_and_user(request)



        async with AsyncSessionLocal() as db:

            service = KnowledgeBaseService(db, tenant_id)

            result = await service.list_knowledge_source(agent_id)

            

            if not result.get("success"):

                status_code = result.get("meta", {}).get("status_code", 400)

                raise HTTPException(status_code=status_code, detail=result.get("error"))



            return result

    except HTTPException:

        raise

    except Exception as e:

        logger.error(f"Error in list_knowledge_bases: {e}")

        raise HTTPException(status_code=500, detail=f"Internal server error: {str(e)}")





# ============================================================================

# GOOGLE DRIVE CONNECTOR ENDPOINTS

# ============================================================================



@router.post(

    "/{kb_id}/google-drive/register",

    response_model=dict,

    status_code=status.HTTP_200_OK,

    summary="Register Google Drive Connection",

    description="Register Google Drive credentials and folder configurations for this KB"

)

async def register_google_drive(

    request: Request,

    kb_id: str,

    gd_request: schemas.GoogleDriveRegister

) -> dict:

    try:

        tenant_id, _ = get_tenant_and_user(request)



        async with AsyncSessionLocal() as db:

            from sqlalchemy import select

            from .models import DatabaseConnection

            import uuid

            

            # Check if a connection already exists to update it (upsert)

            query = select(DatabaseConnection).where(

                DatabaseConnection.kb_id == uuid.UUID(kb_id),

                DatabaseConnection.tenant_id == uuid.UUID(tenant_id)

            )

            db_conn_res = await db.execute(query)

            db_conn = db_conn_res.scalar_one_or_none()



            incoming_creds = dict(gd_request.credentials or {})

            # Secure server fallback: If client_id or client_secret are missing from request payload,
            # use the server's configured environment variables.
            server_client_id = os.getenv("GOOGLE_CLIENT_ID")
            server_client_secret = os.getenv("GOOGLE_CLIENT_SECRET")
            if not incoming_creds.get("client_id") and server_client_id:
                incoming_creds["client_id"] = server_client_id
            if not incoming_creds.get("client_secret") and server_client_secret:
                incoming_creds["client_secret"] = server_client_secret

            # If an existing connection already had credentials, preserve valid refresh_token or access_token
            if db_conn and db_conn.connection_params:
                old_creds = db_conn.connection_params.get("credentials") or db_conn.connection_params
                if isinstance(old_creds, dict):
                    if not incoming_creds.get("refresh_token") and old_creds.get("refresh_token"):
                        incoming_creds["refresh_token"] = old_creds.get("refresh_token")
                    if not incoming_creds.get("access_token") and old_creds.get("access_token"):
                        incoming_creds["access_token"] = old_creds.get("access_token")

            connection_params = {
                "credentials": incoming_creds,
                "folder_urls": gd_request.folder_urls or []
            }

            if db_conn:
                db_conn.db_type = "google_drive"
                db_conn.connection_params = connection_params
            else:
                db_conn = DatabaseConnection(
                    tenant_id=uuid.UUID(tenant_id),
                    kb_id=uuid.UUID(kb_id),
                    db_type="google_drive",
                    connection_params=connection_params
                )
                db.add(db_conn)

            from .models import KnowledgeBase
            kb_query = select(KnowledgeBase).where(
                KnowledgeBase.id == uuid.UUID(kb_id),
                KnowledgeBase.tenant_id == uuid.UUID(tenant_id)
            )
            kb_res = await db.execute(kb_query)
            kb_obj = kb_res.scalar_one_or_none()
            if kb_obj:
                if not kb_obj.name or "(google drive)" not in kb_obj.name.lower():
                    kb_obj.name = "Google Drive Knowledge"
                    db.add(kb_obj)

            await db.commit()

            try:
                from .service import KnowledgeBaseService
                service = KnowledgeBaseService(db, tenant_id)
                await service.neo4j_repo.execute_write(
                    """
                    MATCH (kb:KnowledgeBase {id: $kb_id, tenant_id: $tenant_id})
                    SET kb.name = 'Google Drive Knowledge'
                    """,
                    {"kb_id": kb_id, "tenant_id": str(tenant_id)}
                )
            except Exception as neo_err:
                logger.warning(f"Failed to update Neo4j KB name during register: {neo_err}")

            return format_success(

                {"success": True},

                meta={"message": "Google Drive connection registered successfully"}

            )

    except HTTPException:

        raise

    except Exception as e:

        logger.error(f"Error in register_google_drive: {e}")

        raise HTTPException(status_code=500, detail=f"Internal server error: {str(e)}")






@router.get(
    "/{kb_id}/google-drive/files",
    response_model=dict,
    status_code=status.HTTP_200_OK,
    summary="List Google Drive Files",
    description="List files and folders from the connected Google Drive for selective ingestion."
)
async def list_google_drive_files(request: Request, kb_id: str, parent_id: Optional[str] = None) -> dict:
    try:
        tenant_id, _ = get_tenant_and_user(request)
        async with AsyncSessionLocal() as db:
            service = KnowledgeBaseService(db, tenant_id)
            return await service.list_google_drive_directory(kb_id=kb_id, parent_id=parent_id)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in list_google_drive_files: {e}")
        raise HTTPException(status_code=500, detail=f"Internal server error: {str(e)}")

@router.post(

    "/{kb_id}/google-drive/sync",

    response_model=dict,

    status_code=status.HTTP_200_OK,

    summary="Synchronize Google Drive to Graph",

    description="Crawl Google Drive, download files, generate embeddings, and load them into Neo4j graph"

)

async def sync_google_drive_to_graph(request: Request, kb_id: str, sync_req: Optional[schemas.GoogleDriveSyncRequest] = None) -> dict:

    try:

        tenant_id, user_id = get_tenant_and_user(request)
        corr = extract_traceparent(dict(request.headers))
        req_file_ids = sync_req.file_ids if sync_req else None
        req_folder_ids = sync_req.folder_ids if sync_req else None

        async with workflow_trace(
            name="kb_sync_google_drive",
            module="google_drive_connector",
            entry_point="http_kb_sync_google_drive",
            tenant_id=str(tenant_id),
            user_id=str(user_id) if user_id is not None else "system",
            session_id=f"kb-{kb_id}",
            request_id=request.headers.get("X-Request-ID"),
            correlation=corr,
            input={
                "kb_id": kb_id,
                "file_count": len(req_file_ids or []),
                "folder_count": len(req_folder_ids or []),
            },
            metadata={"kb_id": kb_id, "connector": "google_drive"},
            omit_content=True,
            tags=["connector", "google_drive", "http"],
        ) as obs:
            async with AsyncSessionLocal() as db:

                from sqlalchemy import select

                from .models import DatabaseConnection

                from datetime import datetime

                import uuid

                

                query = select(DatabaseConnection).where(

                    DatabaseConnection.kb_id == uuid.UUID(kb_id),

                    DatabaseConnection.tenant_id == uuid.UUID(tenant_id),

                    DatabaseConnection.db_type == "google_drive"

                )

                res = await db.execute(query)

                db_conn = res.scalar_one_or_none()

                if not db_conn:

                    raise HTTPException(status_code=404, detail="No registered Google Drive connection found for this KB")



                connection_params = db_conn.connection_params or {}

                credentials = connection_params.get("credentials") or connection_params

                folder_urls = connection_params.get("folder_urls", [])



                service = KnowledgeBaseService(db, tenant_id)

                file_ids = req_file_ids
                folder_ids = req_folder_ids
                user_email = (sync_req.user_email or sync_req.email) if sync_req else (credentials.get("primary_admin_email") or connection_params.get("primary_admin_email"))

                try:
                    from app.worker.queue import get_redis_pool
                    redis_pool = await get_redis_pool()
                    tp_out = obs.get_traceparent()
                    enqueue_kwargs = {"traceparent": tp_out} if tp_out else {}
                    job = await redis_pool.enqueue_job(
                        "google_drive_sync_job",
                        kb_id=kb_id,
                        tenant_id=tenant_id,
                        credentials=credentials,
                        folder_urls=folder_urls,
                        file_ids=file_ids,
                        folder_ids=folder_ids,
                        user_email=user_email,
                        **enqueue_kwargs,
                    )
                    db_conn.last_synced_at = datetime.now()
                    await db.commit()
                    obs.set_output({"kb_id": kb_id, "job_id": str(getattr(job, "job_id", "")), "status": "queued"})
                    return format_success(
                        {
                            "job_id": job.job_id,
                            "kb_id": kb_id,
                            "status": "queued",
                            "files_queued": len(file_ids) if file_ids else 0,
                            "folders_queued": len(folder_ids) if folder_ids else 0,
                        },
                        meta={"message": "Google Drive sync queued to Redis background worker successfully"}
                    )
                except Exception as queue_err:
                    logger.warning(f"Redis queue unavailable ({queue_err}), falling back to inline synchronous sync.")
                    result = await service.sync_google_drive_source(
                        kb_id=kb_id,
                        credentials_dict=credentials,
                        folder_urls=folder_urls,
                        file_ids=file_ids,
                        folder_ids=folder_ids,
                        user_email=user_email
                    )

                    if not result.get("success"):
                        obs.set_error(result.get("error") or "google_drive_sync_failed")
                        raise HTTPException(status_code=400, detail=result.get("error"))

                    db_conn.last_synced_at = datetime.now()
                    await db.commit()
                    data = result.get("data") or {}
                    obs.set_output({
                        "success": True,
                        "files_synced": data.get("files_synced", 0),
                        "folders_synced": data.get("folders_synced", 0),
                        "fallback_inline": True,
                    })
                    return result

    except HTTPException:

        raise

    except Exception as e:

        logger.error(f"Error in sync_google_drive_to_graph: {e}")

        raise HTTPException(status_code=500, detail=f"Internal server error: {str(e)}")


# ============================================================================
# SHAREPOINT CONNECTOR ENDPOINTS
# ============================================================================

@router.post(
    "/{kb_id}/sharepoint/register",
    response_model=dict,
    status_code=status.HTTP_200_OK,
    summary="Register SharePoint Connection",
    description="Register SharePoint credentials for this KB"
)
async def register_sharepoint(
    request: Request,
    kb_id: str,
    sp_request: schemas.SharePointRegister
) -> dict:
    try:
        tenant_id, _ = get_tenant_and_user(request)
        async with AsyncSessionLocal() as db:
            from sqlalchemy import select
            from .models import DatabaseConnection
            import uuid
            
            query = select(DatabaseConnection).where(
                DatabaseConnection.kb_id == uuid.UUID(kb_id),
                DatabaseConnection.tenant_id == uuid.UUID(tenant_id)
            )
            db_conn_res = await db.execute(query)
            db_conn = db_conn_res.scalar_one_or_none()

            import os
            # Always use the backend's secure environment variables instead of trusting the frontend payload
            backend_credentials = {
                "client_id": os.getenv("MS_CLIENT_ID"),
                "client_secret": os.getenv("MS_CLIENT_SECRET"),
                "tenant_id": os.getenv("MS_TENANT_ID") or "common",
            }
            
            connection_params = {
                "credentials": backend_credentials,
                "site_urls": sp_request.site_urls or []
            }

            if db_conn:
                # Merge with existing to preserve access tokens if they somehow exist
                existing_creds = db_conn.connection_params.get("credentials", {})
                existing_creds.update(backend_credentials)
                connection_params["credentials"] = existing_creds
                
                db_conn.db_type = "sharepoint"
                db_conn.connection_params = connection_params
            else:
                db_conn = DatabaseConnection(
                    tenant_id=uuid.UUID(tenant_id),
                    kb_id=uuid.UUID(kb_id),
                    db_type="sharepoint",
                    connection_params=connection_params
                )
                db.add(db_conn)

            from .models import KnowledgeBase
            from sqlalchemy import select
            kb_query = select(KnowledgeBase).where(
                KnowledgeBase.id == uuid.UUID(kb_id),
                KnowledgeBase.tenant_id == uuid.UUID(tenant_id)
            )
            kb_res = await db.execute(kb_query)
            kb_obj = kb_res.scalar_one_or_none()
            if kb_obj:
                if not kb_obj.name or "(sharepoint)" not in kb_obj.name.lower():
                    kb_obj.name = "SharePoint Knowledge"
                    db.add(kb_obj)

            await db.commit()

            try:
                from .service import KnowledgeBaseService
                service = KnowledgeBaseService(db, tenant_id)
                await service.neo4j_repo.execute_write(
                    """
                    MATCH (kb:KnowledgeBase {id: $kb_id, tenant_id: $tenant_id})
                    SET kb.name = 'SharePoint Knowledge'
                    """,
                    {"kb_id": kb_id, "tenant_id": str(tenant_id)}
                )
            except Exception as neo_err:
                logger.warning(f"Failed to update Neo4j KB name during sharepoint register: {neo_err}")
            return format_success(
                {"success": True},
                meta={"message": "SharePoint connection registered successfully"}
            )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in register_sharepoint: {e}")
        raise HTTPException(status_code=500, detail=f"Internal server error: {str(e)}")

@router.get(
    "/{kb_id}/sharepoint/files",
    response_model=dict,
    status_code=status.HTTP_200_OK,
    summary="List SharePoint Files",
    description="List files and folders from the connected SharePoint for selective ingestion."
)
async def list_sharepoint_files(request: Request, kb_id: str, parent_id: Optional[str] = None) -> dict:
    try:
        tenant_id, _ = get_tenant_and_user(request)
        async with AsyncSessionLocal() as db:
            service = KnowledgeBaseService(db, tenant_id)
            return await service.list_sharepoint_directory(kb_id=kb_id, parent_id=parent_id)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in list_sharepoint_files: {e}")
        raise HTTPException(status_code=500, detail=f"Internal server error: {str(e)}")

@router.post(
    "/{kb_id}/sharepoint/sync",
    response_model=dict,
    status_code=status.HTTP_200_OK,
    summary="Synchronize SharePoint to Graph",
    description="Crawl SharePoint, download files, generate embeddings, and load them into Neo4j graph"
)
async def sync_sharepoint_to_graph(request: Request, kb_id: str, sync_req: Optional[schemas.SharePointSyncRequest] = None) -> dict:
    try:
        tenant_id, user_id = get_tenant_and_user(request)
        corr = extract_traceparent(dict(request.headers))
        req_file_ids = sync_req.file_ids if sync_req else None
        req_folder_ids = sync_req.folder_ids if sync_req else None

        async with workflow_trace(
            name="kb_sync_sharepoint",
            module="sharepoint_connector",
            entry_point="http_kb_sync_sharepoint",
            tenant_id=str(tenant_id),
            user_id=str(user_id) if user_id is not None else "system",
            session_id=f"kb-{kb_id}",
            request_id=request.headers.get("X-Request-ID"),
            correlation=corr,
            input={
                "kb_id": kb_id,
                "file_count": len(req_file_ids or []),
                "folder_count": len(req_folder_ids or []),
            },
            metadata={"kb_id": kb_id, "connector": "sharepoint"},
            omit_content=True,
            tags=["connector", "sharepoint", "http"],
        ) as obs:
            async with AsyncSessionLocal() as db:
                from sqlalchemy import select
                from .models import DatabaseConnection
                from datetime import datetime
                import uuid
                
                query = select(DatabaseConnection).where(
                    DatabaseConnection.kb_id == uuid.UUID(kb_id),
                    DatabaseConnection.tenant_id == uuid.UUID(tenant_id),
                    DatabaseConnection.db_type == "sharepoint"
                )
                res = await db.execute(query)
                db_conn = res.scalar_one_or_none()
                if not db_conn:
                    raise HTTPException(status_code=404, detail="No registered SharePoint connection found for this KB")

                connection_params = db_conn.connection_params
                credentials = connection_params.get("credentials", {})
                site_urls = connection_params.get("site_urls", [])

                service = KnowledgeBaseService(db, tenant_id)
                file_ids = req_file_ids
                folder_ids = req_folder_ids
                result = await service.sync_sharepoint_source(
                    kb_id=kb_id,
                    credentials_dict=credentials,
                    site_urls=site_urls,
                    file_ids=file_ids,
                    folder_ids=folder_ids
                )

                if not result.get("success"):
                    obs.set_error(result.get("error") or "sharepoint_sync_failed")
                    raise HTTPException(status_code=400, detail=result.get("error"))

                # Update sync status timestamp
                db_conn.last_synced_at = datetime.now()
                await db.commit()

                data = result.get("data") or {}
                obs.set_output({
                    "success": True,
                    "files_synced": data.get("files_synced", 0),
                    "folders_synced": data.get("folders_synced", 0),
                })
                return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in sync_sharepoint_to_graph: {e}")
        raise HTTPException(status_code=500, detail=f"Internal server error: {str(e)}")

# ============================================================================
# ONEDRIVE CONNECTOR ENDPOINTS
# ============================================================================

@router.post(
    "/{kb_id}/onedrive/register",
    response_model=dict,
    status_code=status.HTTP_200_OK,
    summary="Register OneDrive Connection",
    description="Register OneDrive credentials for this KB"
)
async def register_onedrive(
    request: Request,
    kb_id: str,
    od_request: schemas.OneDriveRegister
) -> dict:
    try:
        tenant_id, _ = get_tenant_and_user(request)

        async with AsyncSessionLocal() as db:
            from sqlalchemy import select
            from .models import DatabaseConnection
            import uuid

            query = select(DatabaseConnection).where(
                DatabaseConnection.kb_id == uuid.UUID(kb_id),
                DatabaseConnection.tenant_id == uuid.UUID(tenant_id),
                DatabaseConnection.db_type == "onedrive"
            )
            res = await db.execute(query)
            db_conn = res.scalar_one_or_none()

            server_client_id = os.getenv("MS_CLIENT_ID") or os.getenv("AZURE_CLIENT_ID")
            server_client_secret = os.getenv("MS_CLIENT_SECRET") or os.getenv("AZURE_CLIENT_SECRET")
            server_tenant_id = os.getenv("MS_TENANT_ID") or os.getenv("AZURE_TENANT_ID") or "common"

            merged_credentials = od_request.credentials.copy()
            if server_client_id and not merged_credentials.get("client_id"):
                merged_credentials["client_id"] = server_client_id
            if server_client_secret and not merged_credentials.get("client_secret"):
                merged_credentials["client_secret"] = server_client_secret
            if not merged_credentials.get("tenant_id"):
                merged_credentials["tenant_id"] = server_tenant_id

            if not db_conn:
                db_conn = DatabaseConnection(
                    tenant_id=uuid.UUID(tenant_id),
                    kb_id=uuid.UUID(kb_id),
                    db_type="onedrive",
                    connection_params={
                        "credentials": merged_credentials,
                        "folder_ids": od_request.folder_ids or []
                    }
                )
                db.add(db_conn)
            else:
                db_conn.db_type = "onedrive"
                db_conn.connection_params = {
                    "credentials": merged_credentials,
                    "folder_ids": od_request.folder_ids or []
                }

            await db.commit()

            service = KnowledgeBaseService(db, tenant_id)
            kb_obj = await service.repository.get_by_id(kb_id)
            if kb_obj:
                if not kb_obj.name or "(onedrive)" not in kb_obj.name.lower():
                    kb_obj.name = "OneDrive Knowledge"
                    await db.commit()

            try:
                await service.neo4j_repo.execute_write(
                    """
                    MATCH (kb:KnowledgeBase {id: $kb_id, tenant_id: $tenant_id})
                    SET kb.name = 'OneDrive Knowledge'
                    """,
                    {"kb_id": kb_id, "tenant_id": str(tenant_id)}
                )
            except Exception as neo_err:
                logger.warning(f"Failed to update Neo4j KB name during onedrive register: {neo_err}")

            return format_success(
                {"kb_id": kb_id, "db_type": "onedrive"},
                meta={"message": "OneDrive connection registered successfully"}
            )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in register_onedrive: {e}")
        raise HTTPException(status_code=500, detail=f"Internal server error: {str(e)}")


@router.get(
    "/{kb_id}/onedrive/files",
    response_model=dict,
    status_code=status.HTTP_200_OK,
    summary="List OneDrive Files",
    description="List files and folders from the connected OneDrive for selective ingestion."
)
async def list_onedrive_files(request: Request, kb_id: str, parent_id: Optional[str] = None) -> dict:
    try:
        tenant_id, _ = get_tenant_and_user(request)
        async with AsyncSessionLocal() as db:
            service = KnowledgeBaseService(db, tenant_id)
            return await service.list_onedrive_directory(kb_id=kb_id, parent_id=parent_id)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in list_onedrive_files: {e}")
        raise HTTPException(status_code=500, detail=f"Internal server error: {str(e)}")


@router.post(
    "/{kb_id}/onedrive/sync",
    response_model=dict,
    status_code=status.HTTP_200_OK,
    summary="Synchronize OneDrive to Graph",
    description="Crawl OneDrive, download files, generate embeddings, and load them into Neo4j graph"
)
async def sync_onedrive_to_graph(request: Request, kb_id: str, sync_req: Optional[schemas.OneDriveSyncRequest] = None) -> dict:
    try:
        tenant_id, user_id = get_tenant_and_user(request)
        corr = extract_traceparent(dict(request.headers))
        req_file_ids = sync_req.file_ids if sync_req else None
        req_folder_ids = sync_req.folder_ids if sync_req else None

        async with workflow_trace(
            name="kb_sync_onedrive",
            module="onedrive_connector",
            entry_point="http_kb_sync_onedrive",
            tenant_id=str(tenant_id),
            user_id=str(user_id) if user_id is not None else "system",
            session_id=f"kb-{kb_id}",
            request_id=request.headers.get("X-Request-ID"),
            correlation=corr,
            input={
                "kb_id": kb_id,
                "file_count": len(req_file_ids or []),
                "folder_count": len(req_folder_ids or []),
            },
            metadata={"kb_id": kb_id, "connector": "onedrive"},
            omit_content=True,
            tags=["connector", "onedrive", "http"],
        ) as obs:
            async with AsyncSessionLocal() as db:
                from sqlalchemy import select
                from .models import DatabaseConnection
                from datetime import datetime
                import uuid

                query = select(DatabaseConnection).where(
                    DatabaseConnection.kb_id == uuid.UUID(kb_id),
                    DatabaseConnection.tenant_id == uuid.UUID(tenant_id),
                    DatabaseConnection.db_type == "onedrive"
                )
                res = await db.execute(query)
                db_conn = res.scalar_one_or_none()
                if not db_conn:
                    raise HTTPException(status_code=404, detail="No registered OneDrive connection found for this KB")

                connection_params = db_conn.connection_params
                credentials = connection_params.get("credentials", {})
                if not credentials:
                    credentials = {
                        "access_token": connection_params.get("access_token"),
                        "refresh_token": connection_params.get("refresh_token")
                    }

                service = KnowledgeBaseService(db, tenant_id)
                file_ids = req_file_ids
                folder_ids = req_folder_ids

                try:
                    from app.worker.queue import get_redis_pool
                    redis_pool = await get_redis_pool()
                    tp_out = obs.get_traceparent()
                    enqueue_kwargs = {"traceparent": tp_out} if tp_out else {}
                    job = await redis_pool.enqueue_job(
                        "onedrive_sync_job",
                        kb_id=kb_id,
                        tenant_id=tenant_id,
                        credentials=credentials,
                        file_ids=file_ids,
                        folder_ids=folder_ids,
                        **enqueue_kwargs,
                    )
                    db_conn.last_synced_at = datetime.now()
                    await db.commit()
                    obs.set_output({"kb_id": kb_id, "job_id": str(getattr(job, "job_id", "")), "status": "queued"})
                    return format_success(
                        {
                            "job_id": job.job_id,
                            "kb_id": kb_id,
                            "status": "queued",
                            "files_queued": len(file_ids) if file_ids else 0,
                            "folders_queued": len(folder_ids) if folder_ids else 0,
                        },
                        meta={"message": "OneDrive sync queued to Redis background worker successfully"}
                    )
                except Exception as queue_err:
                    logger.warning(f"Redis queue unavailable ({queue_err}), running inline sync for OneDrive.")
                    result = await service.sync_onedrive_source(
                        kb_id=kb_id,
                        credentials_dict=credentials,
                        file_ids=file_ids,
                        folder_ids=folder_ids
                    )

                    if not result.get("success"):
                        obs.set_error(result.get("error") or "onedrive_sync_failed")
                        raise HTTPException(status_code=400, detail=result.get("error"))

                    db_conn.last_synced_at = datetime.now()
                    await db.commit()

                    data = result.get("data") or {}
                    obs.set_output({
                        "success": True,
                        "files_synced": data.get("files_synced", 0),
                        "folders_synced": data.get("folders_synced", 0),
                        "fallback_inline": True,
                    })
                    return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in sync_onedrive_to_graph: {e}")
        raise HTTPException(status_code=500, detail=f"Internal server error: {str(e)}")

# ============================================================================
# GMAIL CONNECTOR ENDPOINTS
# ============================================================================

@router.post(
    "/{kb_id}/gmail/register",
    response_model=dict,
    status_code=status.HTTP_200_OK,
    summary="Register Gmail Connection",
    description="Register Gmail credentials for this KB",
    dependencies=[Depends(require_gmail_enabled)]
)
async def register_gmail(
    request: Request,
    kb_id: str,
    gm_request: schemas.GmailRegister
) -> dict:
    try:
        tenant_id, _ = get_tenant_and_user(request)
        async with AsyncSessionLocal() as db:
            from sqlalchemy import select
            from .models import DatabaseConnection
            import uuid
            
            query = select(DatabaseConnection).where(
                DatabaseConnection.kb_id == uuid.UUID(kb_id),
                DatabaseConnection.tenant_id == uuid.UUID(tenant_id)
            )
            db_conn_res = await db.execute(query)
            db_conn = db_conn_res.scalar_one_or_none()

            connection_params = gm_request.credentials

            if db_conn:
                db_conn.db_type = "gmail"
                db_conn.connection_params = connection_params
            else:
                db_conn = DatabaseConnection(
                    tenant_id=uuid.UUID(tenant_id),
                    kb_id=uuid.UUID(kb_id),
                    db_type="gmail",
                    connection_params=connection_params
                )
                db.add(db_conn)

            await db.commit()
            return format_success(
                {"success": True},
                meta={"message": "Gmail connection registered successfully"}
            )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in register_gmail: {e}")
        raise HTTPException(status_code=500, detail=f"Internal server error: {str(e)}")


@router.post(
    "/{kb_id}/gmail/sync",
    response_model=dict,
    status_code=status.HTTP_200_OK,
    summary="Synchronize Gmail to Graph",
    description="Crawl Gmail, fetch messages, generate embeddings, and load them into Neo4j graph",
    dependencies=[Depends(require_gmail_enabled)]
)
async def sync_gmail_to_graph(request: Request, kb_id: str, sync_req: schemas.GmailSyncRequest) -> dict:
    try:
        tenant_id, user_id = get_tenant_and_user(request)
        if sync_req.email and not sync_req.user_email:
            sync_req.user_email = sync_req.email
        corr = extract_traceparent(dict(request.headers))
        async with workflow_trace(
            name="kb_sync_gmail",
            module="gmail_connector",
            entry_point="http_kb_sync_gmail",
            tenant_id=str(tenant_id),
            user_id=str(user_id) if user_id is not None else "system",
            session_id=f"kb-{kb_id}",
            request_id=request.headers.get("X-Request-ID"),
            correlation=corr,
            input={"kb_id": kb_id, "folder_count": len(sync_req.folder_ids or [])},
            metadata={"kb_id": kb_id, "connector": "gmail"},
            omit_content=True,
            tags=["connector", "gmail", "http"],
        ) as obs:
            async with AsyncSessionLocal() as db:
                from sqlalchemy import select
                from .models import DatabaseConnection
                from datetime import datetime
                import uuid
                
                query = select(DatabaseConnection).where(
                    DatabaseConnection.kb_id == uuid.UUID(kb_id),
                    DatabaseConnection.tenant_id == uuid.UUID(tenant_id),
                    DatabaseConnection.db_type == "gmail"
                )
                res = await db.execute(query)
                db_conn = res.scalar_one_or_none()
                if not db_conn:
                    raise HTTPException(status_code=404, detail="No registered Gmail connection found for this KB")

                service = KnowledgeBaseService(db, tenant_id)
                result = await service.sync_gmail_source(
                    kb_id=kb_id,
                    sync_req=sync_req.model_dump()
                )

                if not result.get("success"):
                    obs.set_error(result.get("error") or "gmail_sync_failed")
                    raise HTTPException(status_code=400, detail=result.get("error"))

                db_conn.last_synced_at = datetime.now()
                await db.commit()
                obs.set_output({"success": True, "kb_id": kb_id, "status": "queued"})
                return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in sync_gmail_to_graph: {e}")
        raise HTTPException(status_code=500, detail=f"Internal server error: {str(e)}")


# ============================================================================
# OUTLOOK CONNECTOR ENDPOINTS
# ============================================================================

@router.post(
    "/{kb_id}/outlook/register",
    response_model=dict,
    status_code=status.HTTP_200_OK,
    summary="Register Outlook Connection",
    description="Register Outlook credentials for this KB"
)
async def register_outlook(
    request: Request,
    kb_id: str,
    ol_request: schemas.OutlookRegister
) -> dict:
    try:
        tenant_id, _ = get_tenant_and_user(request)
        async with AsyncSessionLocal() as db:
            from sqlalchemy import select
            from .models import DatabaseConnection
            import uuid
            
            query = select(DatabaseConnection).where(
                DatabaseConnection.kb_id == uuid.UUID(kb_id),
                DatabaseConnection.tenant_id == uuid.UUID(tenant_id)
            )
            db_conn_res = await db.execute(query)
            db_conn = db_conn_res.scalar_one_or_none()

            connection_params = ol_request.credentials

            if db_conn:
                db_conn.db_type = "outlook"
                db_conn.connection_params = connection_params
            else:
                db_conn = DatabaseConnection(
                    tenant_id=uuid.UUID(tenant_id),
                    kb_id=uuid.UUID(kb_id),
                    db_type="outlook",
                    connection_params=connection_params
                )
                db.add(db_conn)

            await db.commit()
            return format_success(
                {"success": True},
                meta={"message": "Outlook connection registered successfully"}
            )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in register_outlook: {e}")
        raise HTTPException(status_code=500, detail=f"Internal server error: {str(e)}")


@router.post(
    "/{kb_id}/outlook/sync",
    response_model=dict,
    status_code=status.HTTP_200_OK,
    summary="Synchronize Outlook to Graph",
    description="Crawl Outlook, fetch messages, generate embeddings, and load them into Neo4j graph"
)
async def sync_outlook_to_graph(request: Request, kb_id: str, sync_req: schemas.OutlookSyncRequest) -> dict:
    try:
        tenant_id, user_id = get_tenant_and_user(request)
        actual_email = sync_req.user_email or sync_req.email
        if not actual_email:
            raise HTTPException(status_code=400, detail="user_email or email is required for Outlook sync")
        sync_req.user_email = actual_email
        if sync_req.folder_ids and not sync_req.folder_id:
            sync_req.folder_id = sync_req.folder_ids[0]

        corr = extract_traceparent(dict(request.headers))
        async with workflow_trace(
            name="kb_sync_outlook",
            module="outlook_connector",
            entry_point="http_kb_sync_outlook",
            tenant_id=str(tenant_id),
            user_id=str(user_id) if user_id is not None else "system",
            session_id=f"kb-{kb_id}",
            request_id=request.headers.get("X-Request-ID"),
            correlation=corr,
            input={"kb_id": kb_id, "folder_count": len(sync_req.folder_ids or ([sync_req.folder_id] if sync_req.folder_id else []))},
            metadata={"kb_id": kb_id, "connector": "outlook"},
            omit_content=True,
            tags=["connector", "outlook", "http"],
        ) as obs:
            async with AsyncSessionLocal() as db:
                from sqlalchemy import select
                from .models import DatabaseConnection
                from datetime import datetime
                import uuid
                
                query = select(DatabaseConnection).where(
                    DatabaseConnection.kb_id == uuid.UUID(kb_id),
                    DatabaseConnection.tenant_id == uuid.UUID(tenant_id),
                    DatabaseConnection.db_type == "outlook"
                )
                res = await db.execute(query)
                db_conn = res.scalar_one_or_none()
                if not db_conn:
                    raise HTTPException(status_code=404, detail="No registered Outlook connection found for this KB")

                service = KnowledgeBaseService(db, tenant_id)
                result = await service.sync_outlook_source(
                    kb_id=kb_id,
                    sync_req=sync_req.model_dump()
                )

                if not result.get("success"):
                    obs.set_error(result.get("error") or "outlook_sync_failed")
                    raise HTTPException(status_code=400, detail=result.get("error"))

                db_conn.last_synced_at = datetime.now()
                await db.commit()
                data = result.get("data") or {}
                obs.set_output({"success": True, "messages_synced": data.get("messages_synced", 0)})
                return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in sync_outlook_to_graph: {e}")
        raise HTTPException(status_code=500, detail=f"Internal server error: {str(e)}")

# Add to your existing router, or create a new one
@router.get("/{kb_id}/sharepoint/login")
async def sharepoint_login(kb_id: str):
    """Step 1: Redirect user to Microsoft Login"""
    tenant_id = os.getenv("MS_TENANT_ID") or "common"
    client_id = os.getenv("MS_CLIENT_ID")
    redirect_uri = os.getenv("MS_SHAREPOINT_REDIRECT_URI") or "http://localhost:4915/api/v1/knowledge-bases/sharepoint/callback"
    
    # We pass the kb_id in the state parameter so we know which KB to save the token to
    state = kb_id 
    
    auth_url = (
        f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/authorize"
        f"?client_id={client_id}"
        f"&response_type=code"
        f"&redirect_uri={urllib.parse.quote(redirect_uri)}"
        f"&response_mode=query"
        f"&scope=openid profile email offline_access Files.Read.All Sites.Read.All"
        f"&state={state}"
        f"&prompt=select_account"
    )
    return RedirectResponse(auth_url)

@router.get("/sharepoint/callback")
async def sharepoint_callback(code: str, state: str):
    """Step 2: Microsoft redirects here with the auth code. Exchange for tokens."""
    kb_id = state
    tenant_id = os.getenv("MS_TENANT_ID") or "common"
    client_id = os.getenv("MS_CLIENT_ID")
    client_secret = os.getenv("MS_CLIENT_SECRET")
    redirect_uri = os.getenv("MS_SHAREPOINT_REDIRECT_URI") or "http://localhost:4915/api/v1/knowledge-bases/sharepoint/callback"
    
    token_url = f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token"
    
    data = {
        "client_id": client_id,
        "scope": "openid profile email offline_access Files.Read.All Sites.Read.All",
        "code": code,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
        "client_secret": client_secret,
    }
    
    async with httpx.AsyncClient() as client:
        resp = await client.post(token_url, data=data)
        token_data = resp.json()
        
        if "error" in token_data:
            raise HTTPException(status_code=400, detail=token_data.get("error_description"))
            
        access_token = token_data.get("access_token")
        refresh_token = token_data.get("refresh_token")
        expires_in = token_data.get("expires_in", 3600)
        
    # Save tokens to DatabaseConnection
    async with AsyncSessionLocal() as db:
        from sqlalchemy import select
        from .models import KnowledgeBase
        import time as _time
        import uuid
        
        query = select(DatabaseConnection).where(DatabaseConnection.kb_id == uuid.UUID(kb_id))
        res = await db.execute(query)
        db_conn = res.scalar_one_or_none()

        kb_res = await db.execute(select(KnowledgeBase).where(KnowledgeBase.id == uuid.UUID(kb_id)))
        kb_obj = kb_res.scalar_one_or_none()
        resolved_tenant_id = kb_obj.tenant_id if kb_obj else uuid.UUID("506a8be1-fa85-4441-99c7-5e3c1408e15e")
        
        if not db_conn:
            db_conn = DatabaseConnection(
                tenant_id=resolved_tenant_id,
                kb_id=uuid.UUID(kb_id),
                db_type="sharepoint",
                connection_params={}
            )
            db.add(db_conn)
            
        # Update with new OAuth tokens while preserving existing config
        current_params = dict(db_conn.connection_params or {})
        creds = dict(current_params.get("credentials") or {})
        creds["client_id"] = client_id
        creds["client_secret"] = client_secret
        creds["tenant_id"] = tenant_id
        creds["access_token"] = access_token
        if refresh_token:
            creds["refresh_token"] = refresh_token
        creds["expires_at"] = _time.time() + float(expires_in)
        current_params["credentials"] = creds
        
        # Fetch Microsoft User Info
        headers = {"Authorization": f"Bearer {access_token}"}
        async with httpx.AsyncClient() as client:
            me_res = await client.get("https://graph.microsoft.com/v1.0/me", headers=headers)
            if me_res.status_code == 200:
                me_data = me_res.json()
                current_params["credentials"]["microsoft_user_id"] = me_data.get("id")
                current_params["credentials"]["microsoft_email"] = me_data.get("userPrincipalName")
                
        # In case the service layer looks for it at the root too
        current_params["access_token"] = access_token
        if refresh_token:
            current_params["refresh_token"] = refresh_token
        
        # Reassign to trigger SQLAlchemy JSONB update
        from sqlalchemy.orm.attributes import flag_modified
        db_conn.connection_params = current_params
        flag_modified(db_conn, "connection_params")
        
        await db.commit()

        
    return HTMLResponse(
        content="<script>window.close();</script><h2>Successfully connected SharePoint! You can close this window.</h2>"
    )


# ============================================================================
# ONEDRIVE OAUTH ROUTES (1-CLICK FLOW)
# ============================================================================

@router.get("/{kb_id}/onedrive/login")
async def onedrive_login(kb_id: str):
    """Step 1: Redirect user to Microsoft Login for OneDrive access"""
    tenant_id = os.getenv("MS_TENANT_ID") or os.getenv("AZURE_TENANT_ID") or "common"
    client_id = os.getenv("MS_CLIENT_ID") or os.getenv("AZURE_CLIENT_ID")
    redirect_uri = os.getenv("ONEDRIVE_REDIRECT_URI") or "http://localhost:4915/api/v1/knowledge-bases/onedrive/callback"
    scopes = "openid profile email offline_access Files.Read Files.Read.All User.Read"

    auth_url = (
        f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/authorize"
        f"?client_id={client_id}"
        f"&response_type=code"
        f"&redirect_uri={urllib.parse.quote(redirect_uri)}"
        f"&response_mode=query"
        f"&scope={urllib.parse.quote(scopes)}"
        f"&state={kb_id}"
        f"&prompt=select_account"
    )
    logger.info(f"OneDrive OAuth auth_url generated for KB {kb_id}")
    return RedirectResponse(auth_url)


@router.get("/onedrive/callback")
async def onedrive_callback(code: str, state: str):
    """Step 2: Microsoft redirects here with the auth code. Exchange for tokens and store."""
    kb_id = state
    tenant_id = os.getenv("MS_TENANT_ID") or os.getenv("AZURE_TENANT_ID") or "common"
    client_id = os.getenv("MS_CLIENT_ID") or os.getenv("AZURE_CLIENT_ID")
    client_secret = os.getenv("MS_CLIENT_SECRET") or os.getenv("AZURE_CLIENT_SECRET")
    redirect_uri = os.getenv("ONEDRIVE_REDIRECT_URI") or "http://localhost:4915/api/v1/knowledge-bases/onedrive/callback"
    scopes = "openid profile email offline_access Files.Read Files.Read.All User.Read"

    token_url = f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token"

    data = {
        "client_id": client_id,
        "scope": scopes,
        "code": code,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
        "client_secret": client_secret,
    }

    async with httpx.AsyncClient() as client:
        resp = await client.post(token_url, data=data)
        token_data = resp.json()

        if "error" in token_data:
            logger.error(f"OneDrive token exchange error: {token_data}")
            raise HTTPException(status_code=400, detail=token_data.get("error_description"))

        access_token = token_data.get("access_token")
        refresh_token = token_data.get("refresh_token")

    async with AsyncSessionLocal() as db:
        from sqlalchemy import select
        from .models import DatabaseConnection, KnowledgeBase
        import uuid

        query = select(DatabaseConnection).where(
            DatabaseConnection.kb_id == uuid.UUID(kb_id),
            DatabaseConnection.db_type == "onedrive"
        )
        res = await db.execute(query)
        db_conn = res.scalar_one_or_none()

        kb_query = select(KnowledgeBase).where(KnowledgeBase.id == uuid.UUID(kb_id))
        kb_res = await db.execute(kb_query)
        kb_record = kb_res.scalar_one_or_none()
        resolved_tenant_id = kb_record.tenant_id if kb_record else uuid.UUID("506a8be1-fa85-4441-99c7-5e3c1408e15e")

        if not db_conn:
            db_conn = DatabaseConnection(
                tenant_id=resolved_tenant_id,
                kb_id=uuid.UUID(kb_id),
                db_type="onedrive",
                connection_params={}
            )
            db.add(db_conn)

        current_params = db_conn.connection_params or {}
        if "credentials" not in current_params:
            current_params["credentials"] = {}

        current_params["credentials"]["access_token"] = access_token
        current_params["credentials"]["refresh_token"] = refresh_token

        headers = {"Authorization": f"Bearer {access_token}"}
        async with httpx.AsyncClient() as client:
            me_res = await client.get("https://graph.microsoft.com/v1.0/me", headers=headers)
            if me_res.status_code == 200:
                me_data = me_res.json()
                current_params["credentials"]["microsoft_user_id"] = me_data.get("id")
                current_params["credentials"]["microsoft_email"] = me_data.get("userPrincipalName") or me_data.get("mail")

        current_params["access_token"] = access_token
        current_params["refresh_token"] = refresh_token

        from sqlalchemy.orm.attributes import flag_modified
        db_conn.connection_params = current_params
        flag_modified(db_conn, "connection_params")

        if kb_record:
            if not kb_record.name or "(onedrive)" not in kb_record.name.lower():
                kb_record.name = "OneDrive Knowledge"

        await db.commit()

    from fastapi.responses import HTMLResponse
    return HTMLResponse(
        content="""<script>
            if (window.opener) {
                window.opener.postMessage({ type: 'ONEDRIVE_AUTH_SUCCESS', kb_id: '""" + kb_id + """' }, '*');
            }
            window.close();
        </script><h2>Successfully connected OneDrive! You can close this window.</h2>"""
    )


# ============================================================================
# GOOGLE OAUTH ROUTES (DRIVE & GMAIL - SEPARATE LEAST-PRIVILEGE FLOWS)
# ============================================================================

@router.get("/{kb_id}/google-drive/login")
async def google_drive_login(kb_id: str):
    client_id = os.getenv("GOOGLE_CLIENT_ID")
    redirect_uri = os.getenv("GOOGLE_DRIVE_REDIRECT_URI") or os.getenv("GOOGLE_REDIRECT_URI") or "http://localhost:4915/api/v1/knowledge-bases/google-drive/callback"
    state = kb_id
    scope_param = urllib.parse.quote(" ".join(DRIVE_OAUTH_SCOPES))
    auth_url = (
        f"https://accounts.google.com/o/oauth2/v2/auth"
        f"?client_id={client_id}"
        f"&redirect_uri={urllib.parse.quote(redirect_uri)}"
        f"&response_type=code"
        f"&scope={scope_param}"
        f"&access_type=offline"
        f"&prompt=consent"
        f"&state={state}"
    )
    logger.info("GOOGLE DRIVE OAUTH URL: %s", auth_url)
    logger.info("GOOGLE DRIVE OAUTH SCOPES: %s", DRIVE_OAUTH_SCOPES)
    return RedirectResponse(auth_url)


@router.get("/google-drive/callback")
async def google_drive_callback(code: str, state: str):
    kb_id = state
    client_id = os.getenv("GOOGLE_CLIENT_ID")
    client_secret = os.getenv("GOOGLE_CLIENT_SECRET")
    redirect_uri = os.getenv("GOOGLE_DRIVE_REDIRECT_URI") or os.getenv("GOOGLE_REDIRECT_URI") or "http://localhost:4915/api/v1/knowledge-bases/google-drive/callback"
    token_url = "https://oauth2.googleapis.com/token"
    data = {
        "client_id": client_id,
        "client_secret": client_secret,
        "code": code,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
    }
    async with httpx.AsyncClient() as client:
        resp = await client.post(token_url, data=data)
        token_data = resp.json()
        if "error" in token_data:
            raise HTTPException(status_code=400, detail=token_data.get("error_description"))
        access_token = token_data.get("access_token")
        refresh_token = token_data.get("refresh_token")

    # Fetch user info (email)
    user_email = None
    try:
        async with httpx.AsyncClient() as client:
            u_resp = await client.get(
                "https://www.googleapis.com/oauth2/v1/userinfo",
                headers={"Authorization": f"Bearer {access_token}"}
            )
            if u_resp.status_code == 200:
                user_email = u_resp.json().get("email")
    except Exception as e:
        logger.warning(f"Failed to fetch Google Drive userinfo: {e}")

    async with AsyncSessionLocal() as db:
        from sqlalchemy import select
        from app.modules.knowledge_bases.models import KnowledgeBase
        query = select(DatabaseConnection).where(DatabaseConnection.kb_id == uuid.UUID(kb_id))
        res = await db.execute(query)
        db_conn = res.scalar_one_or_none()

        kb_res = await db.execute(select(KnowledgeBase).where(KnowledgeBase.id == uuid.UUID(kb_id)))
        kb_obj = kb_res.scalar_one_or_none()
        tenant_id = kb_obj.tenant_id if kb_obj else uuid.UUID("506a8be1-fa85-4441-99c7-5e3c1408e15e")

        credentials_dict = {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "client_id": client_id,
            "client_secret": client_secret,
            "primary_admin_email": user_email,
        }
        existing_folders = db_conn.connection_params.get("folder_urls", []) if (db_conn and db_conn.connection_params) else []
        connection_params = {
            "credentials": credentials_dict,
            "access_token": access_token,
            "refresh_token": refresh_token,
            "client_id": client_id,
            "client_secret": client_secret,
            "primary_admin_email": user_email,
            "folder_urls": existing_folders,
        }

        if not db_conn:
            db_conn = DatabaseConnection(
                tenant_id=tenant_id,
                kb_id=uuid.UUID(kb_id),
                db_type="google_drive",
                connection_params=connection_params,
            )
            db.add(db_conn)
        else:
            db_conn.db_type = "google_drive"
            db_conn.connection_params = connection_params
        await db.commit()

    return HTMLResponse(
        content="<script>window.close();</script><h2>Successfully connected Google Drive! You can close this window.</h2>"
    )


@router.get("/{kb_id}/gmail/login", dependencies=[Depends(require_gmail_enabled)])
async def gmail_login(kb_id: str):
    client_id = os.getenv("GOOGLE_CLIENT_ID")
    redirect_uri = os.getenv("GMAIL_REDIRECT_URI") or os.getenv("GOOGLE_REDIRECT_URI") or "http://localhost:4915/api/v1/knowledge-bases/gmail/callback"
    state = kb_id
    scope_param = urllib.parse.quote(" ".join(GMAIL_OAUTH_SCOPES))
    auth_url = (
        f"https://accounts.google.com/o/oauth2/v2/auth"
        f"?client_id={client_id}"
        f"&redirect_uri={urllib.parse.quote(redirect_uri)}"
        f"&response_type=code"
        f"&scope={scope_param}"
        f"&access_type=offline"
        f"&prompt=consent"
        f"&state={state}"
    )
    return RedirectResponse(auth_url)


@router.get("/gmail/callback", dependencies=[Depends(require_gmail_enabled)])
async def gmail_callback(code: str, state: str):
    kb_id = state
    client_id = os.getenv("GOOGLE_CLIENT_ID")
    client_secret = os.getenv("GOOGLE_CLIENT_SECRET")
    redirect_uri = os.getenv("GMAIL_REDIRECT_URI") or os.getenv("GOOGLE_REDIRECT_URI") or "http://localhost:4915/api/v1/knowledge-bases/gmail/callback"
    token_url = "https://oauth2.googleapis.com/token"
    data = {
        "client_id": client_id,
        "client_secret": client_secret,
        "code": code,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
    }
    async with httpx.AsyncClient() as client:
        resp = await client.post(token_url, data=data)
        token_data = resp.json()
        if "error" in token_data:
            raise HTTPException(status_code=400, detail=token_data.get("error_description"))
        access_token = token_data.get("access_token")
        refresh_token = token_data.get("refresh_token")

    # Fetch user info (email)
    user_email = None
    try:
        async with httpx.AsyncClient() as client:
            u_resp = await client.get(
                "https://www.googleapis.com/oauth2/v1/userinfo",
                headers={"Authorization": f"Bearer {access_token}"}
            )
            if u_resp.status_code == 200:
                user_email = u_resp.json().get("email")
    except Exception as e:
        logger.warning(f"Failed to fetch Gmail userinfo: {e}")

    async with AsyncSessionLocal() as db:
        from sqlalchemy import select
        from app.modules.knowledge_bases.models import KnowledgeBase
        query = select(DatabaseConnection).where(DatabaseConnection.kb_id == uuid.UUID(kb_id))
        res = await db.execute(query)
        db_conn = res.scalar_one_or_none()

        kb_res = await db.execute(select(KnowledgeBase).where(KnowledgeBase.id == uuid.UUID(kb_id)))
        kb_obj = kb_res.scalar_one_or_none()
        tenant_id = kb_obj.tenant_id if kb_obj else uuid.UUID("506a8be1-fa85-4441-99c7-5e3c1408e15e")

        credentials_dict = {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "client_id": client_id,
            "client_secret": client_secret,
            "primary_admin_email": user_email,
        }
        connection_params = {
            "credentials": credentials_dict,
            "access_token": access_token,
            "refresh_token": refresh_token,
            "client_id": client_id,
            "client_secret": client_secret,
            "primary_admin_email": user_email,
        }

        if not db_conn:
            db_conn = DatabaseConnection(
                tenant_id=tenant_id,
                kb_id=uuid.UUID(kb_id),
                db_type="gmail",
                connection_params=connection_params,
            )
            db.add(db_conn)
        else:
            db_conn.db_type = "gmail"
            db_conn.connection_params = connection_params
        await db.commit()

    return HTMLResponse(
        content="<script>window.close();</script><h2>Successfully connected Gmail! You can close this window.</h2>"
    )


@router.get("/{kb_id}/outlook/login")
async def outlook_login(kb_id: str):
    tenant_id = os.getenv("MS_TENANT_ID") or "common"
    client_id = os.getenv("MS_CLIENT_ID")
    redirect_uri = os.getenv("MS_OUTLOOK_REDIRECT_URI") or "http://localhost:4915/api/v1/knowledge-bases/outlook/callback"
    state = kb_id
    auth_url = (
        f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/authorize"
        f"?client_id={client_id}"
        f"&response_type=code"
        f"&redirect_uri={urllib.parse.quote(redirect_uri)}"
        f"&response_mode=query"
        f"&scope=offline_access%20User.Read%20Mail.Read"
        f"&state={state}"
    )
    return RedirectResponse(auth_url)

@router.get("/outlook/callback")
async def outlook_callback(code: str, state: str):
    import time as _time
    kb_id = state
    tenant_id = os.getenv("MS_TENANT_ID") or "common"
    client_id = os.getenv("MS_CLIENT_ID")
    client_secret = os.getenv("MS_CLIENT_SECRET")
    redirect_uri = os.getenv("MS_OUTLOOK_REDIRECT_URI") or "http://localhost:4915/api/v1/knowledge-bases/outlook/callback"
    token_url = f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token"
    data = {
        "client_id": client_id,
        "scope": "offline_access User.Read Mail.Read",
        "code": code,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
        "client_secret": client_secret,
    }
    async with httpx.AsyncClient() as client:
        resp = await client.post(token_url, data=data)
        token_data = resp.json()
        if "error" in token_data:
            raise HTTPException(status_code=400, detail=token_data.get("error_description"))
        access_token = token_data.get("access_token")
        refresh_token = token_data.get("refresh_token")
        expires_in = token_data.get("expires_in", 3600)

    user_email = None
    try:
        async with httpx.AsyncClient() as client:
            me_res = await client.get(
                "https://graph.microsoft.com/v1.0/me",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if me_res.status_code == 200:
                me_data = me_res.json()
                user_email = me_data.get("mail") or me_data.get("userPrincipalName")
    except Exception as me_err:
        logger.warning(f"Failed to fetch Outlook /me profile: {me_err}")

    async with AsyncSessionLocal() as db:
        from sqlalchemy import select
        from .models import KnowledgeBase
        query = select(DatabaseConnection).where(DatabaseConnection.kb_id == uuid.UUID(kb_id))
        res = await db.execute(query)
        db_conn = res.scalar_one_or_none()

        kb_res = await db.execute(select(KnowledgeBase).where(KnowledgeBase.id == uuid.UUID(kb_id)))
        kb_obj = kb_res.scalar_one_or_none()
        resolved_tenant_id = kb_obj.tenant_id if kb_obj else uuid.UUID("506a8be1-fa85-4441-99c7-5e3c1408e15e")

        if not db_conn:
            db_conn = DatabaseConnection(
                tenant_id=resolved_tenant_id,
                kb_id=uuid.UUID(kb_id),
                db_type="outlook",
                connection_params={}
            )
            db.add(db_conn)
        db_conn.db_type = "outlook"
        db_conn.connection_params = {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "client_id": client_id,
            "client_secret": client_secret,
            "tenant_id": tenant_id,
            "expires_at": _time.time() + float(expires_in),
            "primary_admin_email": user_email,
        }
        await db.commit()
    return HTMLResponse(
        content="<script>window.close();</script><h2>Successfully connected Outlook! You can close this window.</h2>"
    )


@router.get("/{kb_id}/outlook/folders", status_code=200)
async def list_outlook_folders(request: Request, kb_id: str):
    try:
        tenant_id, _ = get_tenant_and_user(request)
        async with AsyncSessionLocal() as db:
            service = KnowledgeBaseService(db, tenant_id)
            return await service.list_outlook_folders(kb_id)
    except Exception as e:
        logger.error(f"Error in list_outlook_folders: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/admin/graph-cleanup", status_code=status.HTTP_202_ACCEPTED)
async def trigger_graph_cleanup(request: Request, kb_id: str = None):
    """
    Manually trigger the Graph Cleanup pipeline to merge duplicate entities.
    Because this was removed from the synchronous ingestion path, this should be 
    called periodically via cron or manually by an admin to keep the graph deduplicated.
    """
    tenant_id, user_id = get_tenant_and_user(request)
    
    from app.core.graph_cleanup import GraphCleanupService
    
    parent_corr = extract_traceparent(dict(request.headers))
    if not (parent_corr.trace_id or parent_corr.traceparent):
        parent_corr = capture_trace_correlation(
            request_id=request.headers.get("X-Request-ID"),
            source_module="knowledge_bases",
        )

    # Run in background to not block the request
    async def run_cleanup():
        async with workflow_trace(
            name="kb_admin_graph_cleanup",
            module="graph_cleanup",
            entry_point="background_task",
            tenant_id=str(tenant_id),
            user_id=str(user_id) if user_id is not None else "system",
            correlation=parent_corr,
            link_as_child=False,
            is_background_job=True,
            detach_from_parent=True,
            flush_on_exit=True,
            metadata={"kb_id": kb_id},
            omit_content=True,
        ):
            try:
                cleanup_service = GraphCleanupService(tenant_id=tenant_id, kb_id=kb_id)
                await cleanup_service.cleanup_graph()
            except Exception as e:
                logger.error(f"[Admin] Graph cleanup failed for tenant {tenant_id}: {e}", exc_info=True)

    import asyncio
    asyncio.create_task(run_cleanup())
    
    return {
        "success": True,
        "message": f"Graph cleanup task initiated in the background for tenant {tenant_id}"
    }


# ============================================================================
# WEBSITE SITEMAP MONITOR & SYNC ROUTES
# ============================================================================

@router.post(
    "/monitor/website/preview-diff",
    summary="Preview Sitemap Diff",
    description="Inspects what pages in a sitemap are new versus already crawled. Returns un-crawled pages so user can review and confirm.",
)
async def preview_sitemap_diff(
    request: Request,
    payload: dict,
) -> dict:
    sitemap_url = (payload.get("sitemap_url") or payload.get("url") or "").strip()
    kb_id = payload.get("kb_id")

    if not sitemap_url:
        raise HTTPException(status_code=400, detail="sitemap_url is required")

    async with AsyncSessionLocal() as db:
        from .services.monitor_service import SitemapMonitorService
        res = await SitemapMonitorService.preview_sitemap_diff(db, sitemap_url=sitemap_url, kb_id=kb_id)
        return format_success(res)


@router.post(
    "/monitor/website",

    summary="Register Website Monitor",
    description="Register a website sitemap URL to monitor for new/modified content. Automatically schedules periodic diff checks and triggers GCrawl auto-ingest into the knowledge base.",
)
async def create_website_monitor(
    request: Request,
    payload: schemas.WebsiteMonitorCreate,
) -> dict:
    """Create a website sitemap monitor."""
    tenant_id, user_id = get_tenant_and_user(request)
    user_email = getattr(request.state, "user_email", None)

    async with AsyncSessionLocal() as db:
        from .models import WebsiteMonitor
        from .services.monitor_service import SitemapMonitorService
        from app.modules.auth.models import User

        recipient_email = payload.notify_email
        if not recipient_email:
            user_obj = await db.get(User, user_id)
            if user_obj and user_obj.email:
                recipient_email = user_obj.email

        gcrawl_id = await SitemapMonitorService.register_gcrawl_monitor(
            sitemap_url=payload.sitemap_url.strip(),
            manual_trigger=getattr(payload, "manual_trigger", False),
            schedule_interval_days=payload.schedule_interval_days or 1
        )

        monitor = WebsiteMonitor(
            tenant_id=tenant_id,
            user_id=user_id,
            knowledge_base_id=payload.knowledge_base_id,
            sitemap_url=payload.sitemap_url.strip(),
            gcrawl_monitor_id=gcrawl_id,
            manual_trigger=getattr(payload, "manual_trigger", False),
            schedule_interval_days=payload.schedule_interval_days,
            auto_crawl=payload.auto_crawl,
            notify_email=recipient_email,
            is_active=True,
        )
        db.add(monitor)
        await db.commit()
        await db.refresh(monitor)

        parent_corr = extract_traceparent(dict(request.headers))
        if not (parent_corr.trace_id or parent_corr.traceparent):
            parent_corr = capture_trace_correlation(
                request_id=request.headers.get("X-Request-ID"),
                source_module="knowledge_bases",
            )

        # Trigger initial snapshot run in background to establish baseline
        async def initial_sync():
            async with workflow_trace(
                name="website_monitor_initial_sync",
                module="knowledge_bases",
                entry_point="background_task",
                tenant_id=str(tenant_id),
                user_id=str(user_id) if user_id is not None else "system",
                session_id=f"monitor-{monitor.id}",
                correlation=parent_corr,
                link_as_child=False,
                is_background_job=True,
                detach_from_parent=True,
                flush_on_exit=True,
                metadata={"monitor_id": str(monitor.id)},
                omit_content=True,
            ):
                async with AsyncSessionLocal() as bg_db:
                    bg_m = await bg_db.get(WebsiteMonitor, monitor.id)
                    if bg_m:
                        await SitemapMonitorService.check_and_sync(bg_db, bg_m)

        asyncio.create_task(initial_sync())

        return format_success(
            {
                "id": str(monitor.id),
                "sitemap_url": monitor.sitemap_url,
                "knowledge_base_id": str(monitor.knowledge_base_id) if monitor.knowledge_base_id else None,
                "schedule_interval_days": monitor.schedule_interval_days,
                "auto_crawl": monitor.auto_crawl,
                "notify_email": monitor.notify_email,
                "is_active": monitor.is_active,
                "created_at": monitor.created_at.isoformat() if monitor.created_at else None,
            },
            meta={"message": "Website monitor registered successfully. Baseline scan initiated."}
        )


@router.get(
    "/monitor/website",
    summary="List Website Monitors",
    description="List all website monitors registered by the user/tenant.",
)
async def list_website_monitors(request: Request) -> dict:
    tenant_id, user_id = get_tenant_and_user(request)

    async with AsyncSessionLocal() as db:
        from .models import WebsiteMonitor
        stmt = select(WebsiteMonitor).where(
            WebsiteMonitor.tenant_id == tenant_id,
            WebsiteMonitor.is_active == True
        ).order_by(WebsiteMonitor.created_at.desc())

        res = await db.execute(stmt)
        monitors = res.scalars().all()

        data = [
            {
                "id": str(m.id),
                "sitemap_url": m.sitemap_url,
                "knowledge_base_id": str(m.knowledge_base_id) if m.knowledge_base_id else None,
                "schedule_interval_days": m.schedule_interval_days,
                "auto_crawl": m.auto_crawl,
                "notify_email": m.notify_email,
                "total_urls_detected": m.total_urls_detected,
                "last_checked_at": m.last_checked_at.isoformat() if m.last_checked_at else None,
                "created_at": m.created_at.isoformat() if m.created_at else None,
            }
            for m in monitors
        ]
        return format_success(data)


@router.post(
    "/monitor/website/{monitor_id}/sync",
    summary="Sync / Check Now",
    description="Manual on-demand check for new or modified pages in the monitored sitemap. Immediately detects diffs, sends email alert, and triggers GCrawl auto-crawl.",
)
async def sync_website_monitor_now(
    request: Request,
    monitor_id: UUID,
) -> dict:
    tenant_id, user_id = get_tenant_and_user(request)
    user_name = getattr(request.state, "user_name", None)

    async with AsyncSessionLocal() as db:
        from .models import WebsiteMonitor
        from .services.monitor_service import SitemapMonitorService

        monitor = await db.get(WebsiteMonitor, monitor_id)
        if not monitor or monitor.tenant_id != tenant_id:
            raise HTTPException(status_code=404, detail="Website monitor not found")

        corr = extract_traceparent(dict(request.headers))
        async with workflow_trace(
            name="website_monitor_sync_now",
            module="knowledge_bases",
            entry_point="http_kb_monitor",
            tenant_id=str(tenant_id),
            user_id=str(user_id) if user_id is not None else "system",
            session_id=f"monitor-{monitor_id}",
            request_id=request.headers.get("X-Request-ID"),
            correlation=corr,
            input={"monitor_id": str(monitor_id)},
            omit_content=True,
        ) as obs:
            sync_result = await SitemapMonitorService.check_and_sync(
                db=db,
                monitor=monitor,
                user_name=user_name
            )
            obs.set_output({"status": sync_result.get("status"), "chunks_created": sync_result.get("chunks_created", 0)})

        return format_success(
            sync_result,
            meta={"message": f"Sync completed. Found {sync_result.get('new_urls_count', 0)} new URLs."}
        )


@router.delete(
    "/monitor/website/{monitor_id}",
    summary="Delete Website Monitor",
    description="Deactivates or deletes a website sitemap monitor.",
)
async def delete_website_monitor(
    request: Request,
    monitor_id: UUID,
) -> dict:
    tenant_id, _ = get_tenant_and_user(request)

    async with AsyncSessionLocal() as db:
        from .models import WebsiteMonitor
        monitor = await db.get(WebsiteMonitor, monitor_id)
        if not monitor or monitor.tenant_id != tenant_id:
            raise HTTPException(status_code=404, detail="Website monitor not found")

        await db.delete(monitor)
        await db.commit()

        return format_success(
            {"id": str(monitor_id)},
            meta={"message": "Website monitor deleted successfully"}
        )



