import logging
import asyncio
import time
import re
from typing import Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import text
import uuid

from app.core.database import AsyncSessionLocal
from .service import JobService
from app.modules.knowledge_bases.service import KnowledgeBaseService
from app.modules.agents.service import AgentService
from app.modules.knowledge_bases.schemas import KBCreate
from app.core.pdf_extractor import PDFExtractor
from app.core.excel_extractor import ExcelExtractor
from app.core.llm.deepinfra_llm import DeepInfraLLMClient
from app.core.observability import (
    capture_trace_correlation,
    sanitize_source_label,
    workflow_trace,
)
from app.modules.knowledge_bases.services.excel_ingestion_service import ExcelIngestionService

logger = logging.getLogger(__name__)


def classify_document_fast(text: str) -> str:
    """
    Fast regex-based document classifier. Replaces slow LLM classification.
    Analyzes the first 3000 characters for keyword patterns.
    """
    sample = text[:3000].lower()
    
    # Score each type by keyword matches
    patterns = {
        "PRICE_LIST": [r'\bprice\s*list\b', r'\bunit\s*price\b', r'\brate\s*card\b', r'\bmsrp\b', r'\blist\s*price\b'],
        "INVOICE": [r'\binvoice\b', r'\bbill\s*to\b', r'\binv[\.\s\-]?no\b', r'\btax\s*invoice\b', r'\bdue\s*date\b', r'\bamount\s*due\b'],
        "QUOTATION": [r'\bquotation\b', r'\bquote\b', r'\bestimate\b', r'\bproforma\b', r'\bvalidity\b'],
        "PURCHASE_ORDER": [r'\bpurchase\s*order\b', r'\bp\.?o\.?\s*(?:no|number)\b', r'\bship\s*to\b', r'\border\s*(?:no|number)\b'],
        "STOCK_REPORT": [r'\bstock\s*report\b', r'\binventory\b', r'\bsku\b', r'\bquantity\s*on\s*hand\b', r'\bwarehouse\b'],
        "FINANCIAL_STATEMENT": [r'\bbalance\s*sheet\b', r'\bincome\s*statement\b', r'\bcash\s*flow\b', r'\btotal\s*(?:revenue|assets|liabilities)\b', r'\bearnings?\s*per\s*share\b', r'\bfiscal\s*(?:year|quarter)\b', r'\bnet\s*income\b', r'\bgross\s*(?:profit|margin)\b', r'\boperating\s*(?:income|expenses?)\b'],
    }
    
    best_type = "GENERAL"
    best_score = 0
    
    for doc_type, regexes in patterns.items():
        score = sum(1 for r in regexes if re.search(r, sample))
        if score > best_score and score >= 2:  # Need at least 2 keyword matches
            best_score = score
            best_type = doc_type
    
    return best_type

async def run_pdf_ingestion_job(
    tenant_id: str,
    user_id: str,
    agent_id: str,
    job_id: str,
    filename: str,
    content: bytes,
    trace_correlation=None,
):
    """
    Background task for extracting and ingesting a PDF.
    Updates the ProcessingJob table with progress.
    """
    async with workflow_trace(
        name="bg_pdf_ingestion_job",
        module="jobs_worker",
        entry_point="background_task",
        tenant_id=str(tenant_id),
        user_id=str(user_id),
        agent_id=str(agent_id),
        session_id=f"job-{job_id}",
        request_id=f"job-{job_id}",
        correlation=trace_correlation,
        link_as_child=False,
        is_background_job=True,
        detach_from_parent=True,
        flush_on_exit=True,
        input={"job_id": job_id, "filename": sanitize_source_label(filename), "byte_count": len(content)},
        metadata={"job_id": job_id},
        omit_content=True,
    ):
        return await _run_pdf_ingestion_job_impl(tenant_id, user_id, agent_id, job_id, filename, content)


async def _run_pdf_ingestion_job_impl(
    tenant_id: str,
    user_id: str,
    agent_id: str,
    job_id: str,
    filename: str,
    content: bytes
):
    kb_id = None
    logger.info(f"Job {job_id}: *** run_pdf_ingestion_job STARTED for {filename} ({len(content)} bytes) ***")
    try:
        # Calculate file hash
        import hashlib
        file_hash = hashlib.sha256(content).hexdigest()

        async with AsyncSessionLocal() as db:
            # Important: set tenant context!
            await db.execute(
                text("SELECT set_config('app.current_tenant', :tenant_id, false)"),
                {"tenant_id": str(tenant_id)}
            )
            
            job_service = JobService(db, tenant_id)
            # Immediately mark as processing so the job never remains stranded in 'queued'
            await job_service.update_job_progress(job_id, status="processing", progress=2, current_step="Initializing ingestion")
            
            # Check database for duplicate hash or duplicate filename with modified content
            from sqlalchemy import select, or_
            from app.modules.knowledge_bases.models import KnowledgeBase
            import uuid
            
            stmt = select(KnowledgeBase).where(
                KnowledgeBase.tenant_id == uuid.UUID(tenant_id),
                KnowledgeBase.file_hash == file_hash,
                KnowledgeBase.is_active == True
            )
            res = await db.execute(stmt)
            existing_kb = res.scalars().first()
            if existing_kb:
                logger.info(f"Job {job_id}: Duplicate file hash {file_hash} detected in run_pdf_ingestion_job. Skipping processing and linking to existing KB.")
                await job_service.update_job_progress(
                    job_id,
                    status="completed",
                    progress=100,
                    current_step="Complete",
                    kb_id=str(existing_kb.id)
                )
                return

            # Check if there is an existing active KB with same name or s3_path (modified content)
            from app.core.s3 import S3StorageService
            s3_service = S3StorageService()
            s3_url = s3_service.get_s3_url(str(tenant_id), filename)
            is_spreadsheet = filename.lower().endswith(('.csv', '.xls', '.xlsx'))
            kb_name = f"Spreadsheet: {filename}" if is_spreadsheet else f"PDF: {filename}"

            stmt_modified = select(KnowledgeBase).where(
                KnowledgeBase.tenant_id == uuid.UUID(tenant_id),
                KnowledgeBase.is_active == True,
                or_(
                    KnowledgeBase.s3_path == s3_url,
                    KnowledgeBase.name == kb_name
                )
            )
            res_modified = await db.execute(stmt_modified)
            existing_kb_modified = res_modified.scalars().first()
            if existing_kb_modified:
                logger.info(f"Job {job_id}: Modified file upload detected for {filename}. Deleting old KB {existing_kb_modified.id} before re-ingestion.")
                kb_service = KnowledgeBaseService(db, tenant_id)
                await kb_service.delete_kb(str(existing_kb_modified.id), user_id=user_id)

            is_spreadsheet = filename.lower().endswith(('.csv', '.xls', '.xlsx'))
            
            # Update status to processing
            step_name = "Starting Spreadsheet Extraction" if is_spreadsheet else "Starting PDF Extraction (OCR)"
            await job_service.update_job_progress(job_id, status="processing", progress=5, current_step=step_name)
            
            # Step 1: Document Extraction
            logger.info(f"Job {job_id}: Starting extraction for {filename}")
            try:
                table_rows = []
                dataset_schema = None
                structured_records = None
                
                if filename.lower().endswith(('.csv', '.xls', '.xlsx')):
                    document_text, table_rows, dataset_schema = await ExcelExtractor.extract(
                        file_bytes=content,
                        filename=filename,
                    )
                    if table_rows:
                        from app.core.structured_chunker import StructuredRecord
                        columns = list(dataset_schema.get("columns", {}).keys()) if dataset_schema else []
                        structured_records = [
                            StructuredRecord(
                                document_type="spreadsheet",
                                source_file=filename,
                                group_name="Sheet1", # Simplified for now
                                row_index=row.get("row_index", i),
                                columns=columns,
                                values=row.get("row_data", {})
                            )
                            for i, row in enumerate(table_rows)
                        ]
                else:
                    ext = filename.lower().split('.')[-1] if '.' in filename else ''
                    if f".{ext}" in [".doc", ".docx", ".txt", ".md"]:
                        converted = False
                        
                        if ext == "docx":
                            try:
                                from app.core.docx_extractor import DocxExtractor
                                logger.info(f"Job {job_id}: Attempting native DOCX extraction for {filename}")
                                document_text = await DocxExtractor.extract(content, filename)
                                converted = True # Skip the LibreOffice path
                            except Exception as e:
                                logger.error(f"Job {job_id}: Native DOCX extraction failed, falling back to LibreOffice: {e}")
                                converted = False # Fall through to LibreOffice
                                
                        if not converted:
                            try:
                                from app.modules.file_supporter import prepare_for_pdf_pipeline
                                import tempfile
                                import os
                                
                                with tempfile.TemporaryDirectory() as workdir:
                                    temp_input_path = os.path.join(workdir, filename)
                                    with open(temp_input_path, 'wb') as f:
                                        f.write(content)
                                    
                                    logger.info(f"Job {job_id}: Converting {filename} to PDF using prepare_for_pdf_pipeline")
                                    pdf_path = await prepare_for_pdf_pipeline(temp_input_path, workdir)
                                    
                                    with open(pdf_path, 'rb') as f:
                                        content = f.read()
                                        
                                    filename = f"{filename}.pdf"
                                    
                                document_text = await PDFExtractor.extract(
                                    pdf_bytes=content,
                                    filename=filename,
                                    tenant_id=tenant_id,
                                    agent_id=agent_id,
                                )
                                converted = True
                            except Exception as conv_err:
                                logger.warning(f"Job {job_id}: LibreOffice conversion failed or soffice missing ({conv_err}). Falling back to native text parser.")

                        if not converted:
                            from app.core.pdf_extractor import ExtractedText
                            if ext == "docx":
                                # Very old fallback if even LibreOffice fails
                                import zipfile
                                import io
                                import xml.etree.ElementTree as ET
                                with zipfile.ZipFile(io.BytesIO(content)) as docx:
                                    xml_content = docx.read('word/document.xml')
                                    tree = ET.fromstring(xml_content)
                                    paragraphs = []
                                    for elem in tree.iter():
                                        if elem.tag.endswith('t'):
                                            paragraphs.append(elem.text or "")
                                    raw_text = " ".join(paragraphs)
                                document_text = ExtractedText(raw_text, extraction_method="docx_native_fallback")
                            elif ext == "doc":
                                import re
                                import struct
                                import io
                                raw_text = ""
                                try:
                                    import olefile
                                    ole = olefile.OleFileIO(io.BytesIO(content))
                                    if ole.exists('WordDocument'):
                                        word_doc = ole.openstream('WordDocument').read()
                                        fib = word_doc[:1472]
                                        flags = struct.unpack('<H', fib[0x000A:0x000C])[0]
                                        table_name = '1Table' if (flags & 0x0200) else '0Table'
                                        if ole.exists(table_name):
                                            table_stream = ole.openstream(table_name).read()
                                            fcClx = struct.unpack('<I', fib[0x01a2:0x01a6])[0]
                                            lcbClx = struct.unpack('<I', fib[0x01a6:0x01aa])[0]
                                            clx_data = table_stream[fcClx:fcClx + lcbClx]
                                            # Plcfpcd starts after 0x02 clxt byte + 4 bytes length
                                            pcd_data = clx_data[5:]
                                            cp0, cp1 = struct.unpack('<II', pcd_data[:8])
                                            pcd = pcd_data[8:16]
                                            fc = struct.unpack('<I', pcd[2:6])[0]
                                            is_compressed = bool(fc & (1 << 30))
                                            actual_fc = fc & ~(1 << 30)

                                            if is_compressed:
                                                raw_piece = word_doc[actual_fc // 2 : (actual_fc // 2) + (cp1 - cp0)]
                                                doc_extracted_text = raw_piece.decode('latin-1', errors='ignore')
                                            else:
                                                raw_piece = word_doc[actual_fc : actual_fc + (cp1 - cp0) * 2]
                                                doc_extracted_text = raw_piece.decode('utf-16-le', errors='ignore')

                                            clean = doc_extracted_text.replace('\r\r', '\n\n').replace('\r', '\n')
                                            clean = clean.replace('\x07', ' | ')
                                            clean = re.sub(r'[\x00-\x06\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ufffd\ufffe\uffff]', '', clean)
                                            clean = re.sub(r'\n{3,}', '\n\n', clean)
                                            raw_text = clean.strip()
                                except Exception as ole_err:
                                    logger.warning(f"Job {job_id}: OLE piece table extraction failed ({ole_err}), falling back to regex.")

                                if not raw_text:
                                    utf16_matches = re.findall(rb'(?:[\x20-\x7e\t\r\n]\x00){4,}', content)
                                    utf16_text = [m.decode('utf-16-le', errors='ignore').strip() for m in utf16_matches]
                                    ascii_matches = re.findall(rb'[\x20-\x7e\t\r\n]{4,}', content)
                                    ascii_text = [m.decode('latin-1', errors='ignore').strip() for m in ascii_matches]
                                    seen = set()
                                    doc_chunks = []
                                    for t in utf16_text + ascii_text:
                                        cleaned = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]', '', t).strip()
                                        if len(cleaned) >= 4 and cleaned not in seen:
                                            seen.add(cleaned)
                                            doc_chunks.append(cleaned)
                                    raw_text = "\n\n".join(doc_chunks) if doc_chunks else ""

                                document_text = ExtractedText(raw_text, extraction_method="doc_native")
                            else:
                                raw_text = content.decode("utf-8", errors="ignore").replace("\x00", "")
                                document_text = ExtractedText(raw_text, extraction_method="text_native")
                    else:
                        document_text = await PDFExtractor.extract(
                            pdf_bytes=content,
                            filename=filename,
                            tenant_id=tenant_id,
                            agent_id=agent_id,
                        )
            except Exception as e:
                logger.error(f"Job {job_id}: Extraction failed: {e}")
                await job_service.update_job_progress(job_id, status="failed", progress=5, current_step="Extraction", error_message=f"Failed to extract text: {str(e)}")
                return
                
            if not document_text.strip():
                err_step = "Spreadsheet Extraction" if is_spreadsheet else "PDF Extraction"
                err_msg = "Spreadsheet appears to be empty or contains no extractable text." if is_spreadsheet else "PDF appears to be empty or contains no extractable text."
                await job_service.update_job_progress(job_id, status="failed", progress=5, current_step=err_step, error_message=err_msg)
                return
                
            # Classify Document Type (Fast regex classifier - no LLM call needed)
            await job_service.update_job_progress(job_id, status="processing", progress=15, current_step="Classifying Document Type")
            t_classify = time.time()
            document_type = classify_document_fast(document_text)
            logger.info(f"Job {job_id}: Classified document as: {document_type} (took {time.time() - t_classify:.2f}s)")
                
            await job_service.update_job_progress(job_id, status="processing", progress=25, current_step="Extracting Structured Tables")
            
            # Step 1.5: Table Extraction (PDF only)
            if filename.lower().endswith('.pdf'):
                logger.info(f"Job {job_id}: Extracting structured tables")
                raw_markdown = getattr(document_text, "raw_html", None)
                table_rows = await PDFExtractor.extract_tables_to_json(pdf_bytes=content, raw_markdown=raw_markdown, filename=filename)
            
            await job_service.update_job_progress(job_id, status="processing", progress=40, current_step="Creating Knowledge Base Entry")

            # Step 2: Create KB Entry
            from app.core.s3 import S3StorageService
            s3_service = S3StorageService()
            s3_url = s3_service.get_s3_url(str(tenant_id), filename)

            kb_service = KnowledgeBaseService(db, tenant_id)
            kb_name = f"Spreadsheet: {filename}" if is_spreadsheet else f"PDF: {filename}"
            raw_method = getattr(document_text, "extraction_method", "unknown").lower()
            is_fallback_parser = raw_method in ("doc_native", "docx_native", "text_native")

            if is_spreadsheet:
                kb_description = "Automated spreadsheet upload source (Table extraction)"
            else:
                method_display_map = {
                    "gdocz": "Gdocz",
                    "pdfplumber": "pdfplumber",
                    "docx_native": "DOCX Fallback (XML text)",
                    "doc_native": "DOC Fallback (Binary text)",
                    "text_native": "Plain Text Native",
                }
                display_method = method_display_map.get(raw_method, raw_method)
                kb_description = f"Automated document upload source ({display_method} extraction)"
            kb_source = "spreadsheet_upload" if is_spreadsheet else "pdf_upload"

            kb_metadata = {
                "extraction_method": raw_method,
                "is_fallback_parser": is_fallback_parser,
            }

            kb_request = KBCreate(
                name=kb_name,
                description=kb_description,
                agent_id=uuid.UUID(agent_id),
                source=kb_source,
                document_type=document_type,
                dataset_schema=dataset_schema,
                s3_path=s3_url,
                file_hash=file_hash
            )
            
            kb_result = await kb_service.create_knowledge_base(user_id, kb_request)
            if not kb_result.get("success"):
                await job_service.update_job_progress(job_id, status="failed", progress=45, current_step="Creating Knowledge Base Entry", error_message="Failed to create Knowledge Base tracking row in database.")
                return
                
            kb_id = str(kb_result["data"]["kb"].id)
            await job_service.update_job_progress(job_id, status="processing", progress=45, current_step="Knowledge Base Created", kb_id=kb_id)
            
            # Tier 2 Heuristic: Extract Global Identifiers from Tables
            global_identifiers = {}
            if table_rows:
                import re
                id_pattern = re.compile(r'\b(number|no\.?|id|code|reg(istration)?|ref)\b', re.IGNORECASE)
                for row in table_rows:
                    for k, v in row.get("row_data", {}).items():
                        if k and id_pattern.search(str(k)) and v:
                            clean_k = str(k).strip()
                            clean_v = str(v).strip()
                            # Keep it reasonably short to avoid pulling in entire sentences
                            if clean_k not in global_identifiers and clean_v and len(clean_v) < 50:
                                global_identifiers[clean_k] = clean_v

            # Save global identifiers & extraction metadata to KnowledgeBase.metadata_json
            async with AsyncSessionLocal() as db:
                from sqlalchemy import update
                from app.modules.knowledge_bases.models import KnowledgeBase
                
                meta_update = dict(kb_metadata)
                if global_identifiers:
                    formatted_ids = [f"{k} {v}" for k, v in global_identifiers.items()]
                    meta_update["global_identifiers"] = formatted_ids
                
                await db.execute(
                    update(KnowledgeBase)
                    .where(KnowledgeBase.id == uuid.UUID(kb_id))
                    .values(metadata_json=meta_update)
                )
                await db.commit()

            # Step 2.5: Save Table Rows
            if table_rows:
                await kb_service.save_table_rows(kb_id, table_rows, filename=filename, global_identifiers=global_identifiers)
            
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

                parsed_url = await asyncio.to_thread(
                    s3_service.store_parsed_content,
                    str(tenant_id),
                    str(kb_id),
                    raw_content,
                    content_type
                )
            except Exception as e:
                logger.error(f"Job {job_id}: Failed to store parsed content in S3: {e}")

            # Step 3: Ingest Document (Chunking + Embeddings + Neo4j)
            await job_service.update_job_progress(job_id, status="processing", progress=60, current_step="Chunking and Generating Embeddings")
            
            t_ingest_start = time.time()
            logger.info(f"Job {job_id}: Starting embedding and graph ingestion for {kb_id}")

            async def _update_ingest_progress(prog: int, step: str):
                await job_service.update_job_progress(job_id, status="processing", progress=prog, current_step=step)

            from app.core.llm.deepinfra_runtime import (
                build_trusted_privacy_context,
                privacy_request_context,
            )

            job_pgw_ctx = build_trusted_privacy_context(
                request_id=f"job-{job_id}",
                tenant_id=tenant_id,
                user_id=user_id,
                session_id=f"job-{job_id}",
                agent_id=agent_id,
                source_module="jobs_worker",
                purpose="pdf_document_ingestion",
            )
            with privacy_request_context(job_pgw_ctx):
                ingest_result = await kb_service.ingest_document(
                    kb_id, 
                    document_text, 
                    source=s3_url, 
                    s3_path=s3_url,
                    parsed_path=parsed_url,
                    structured_records=structured_records,
                    progress_callback=_update_ingest_progress
                )

            t_ingest_end = time.time()
            logger.info(f"Job {job_id}: Ingestion completed in {t_ingest_end - t_ingest_start:.1f}s")
            
            if not ingest_result.get("success"):
                error_msg = ingest_result.get("error", "Unknown ingestion error")
                await job_service.update_job_progress(job_id, status="failed", progress=80, current_step="Generating Embeddings", error_message=error_msg)
                try:
                    logger.info(f"Job {job_id}: Ingestion failed. Cleaning up KnowledgeBase {kb_id}.")
                    await kb_service.delete_kb(kb_id, user_id=user_id)
                except Exception as cleanup_err:
                    logger.error(f"Job {job_id}: Failed to clean up KnowledgeBase {kb_id} after ingestion failure: {cleanup_err}")
                return
                
            if getattr(document_text, "extraction_incomplete", False):
                failed_pages = getattr(document_text, "failed_pages", [])
                try:
                    from app.modules.knowledge_bases.models import DocumentIngestionRun
                    from sqlalchemy import update
                    import json
                    structured_error = json.dumps({"incomplete": True, "failed_pages": failed_pages})
                    await db.execute(
                        update(DocumentIngestionRun)
                        .where(DocumentIngestionRun.document_id == uuid.UUID(kb_id))
                        .values(error_message=structured_error)
                    )
                    await db.commit()
                except Exception as meta_err:
                    logger.error(f"Job {job_id}: Failed to persist extraction incomplete metadata: {meta_err}")

            # Step 4: Generate Semantic Summary
            await job_service.update_job_progress(job_id, status="processing", progress=90, current_step="Generating semantic summary")
            try:
                from app.modules.knowledge_bases.kb_summary import generate_kb_summary_embedding
                await generate_kb_summary_embedding(kb_id, db)
            except Exception as summary_err:
                logger.error(f"Job {job_id}: Failed to generate semantic summary for KB {kb_id}: {summary_err}")
                # Intentional non-blocking behavior: A KB left with summary_embedding=None will still work via FileRouter's exact-identifier fallback tier.

            # Success!
            await job_service.update_job_progress(job_id, status="completed", progress=100, current_step="Complete")
            logger.info(f"Job {job_id}: Successfully completed!")

    except (Exception, asyncio.CancelledError) as e:
        logger.error(f"Job {job_id}: Unexpected error: {e}", exc_info=True)
        try:
            async with AsyncSessionLocal() as db:
                await db.execute(
                    text("SELECT set_config('app.current_tenant', :tenant_id, false)"),
                    {"tenant_id": str(tenant_id)}
                )
                job_service = JobService(db, tenant_id)
                await job_service.update_job_progress(job_id, status="failed", error_message=f"Internal Server Error: {str(e)}")
                if kb_id:
                    try:
                        logger.info(f"Job {job_id}: Ingestion failed due to unexpected error. Cleaning up KnowledgeBase {kb_id}.")
                        kb_service = KnowledgeBaseService(db, tenant_id)
                        await kb_service.delete_kb(kb_id, user_id=user_id)
                    except Exception as cleanup_err:
                        logger.error(f"Job {job_id}: Failed to clean up KnowledgeBase {kb_id} after unexpected error: {cleanup_err}")
        except Exception as rollback_err:
            logger.error(f"Job {job_id}: Failed to update job status on error: {rollback_err}")


async def run_excel_ingestion_job(
    tenant_id: str,
    user_id: str,
    agent_id: str,
    job_id: str,
    filename: str,
    content: bytes,
    trace_correlation=None,
):
    """
    Background task for extracting and ingesting an Excel/CSV file using ESDIP v3.
    """
    async with workflow_trace(
        name="bg_excel_ingestion_job",
        module="jobs_worker",
        entry_point="background_task",
        tenant_id=str(tenant_id),
        user_id=str(user_id),
        agent_id=str(agent_id),
        session_id=f"job-{job_id}",
        request_id=f"job-{job_id}",
        correlation=trace_correlation,
        link_as_child=False,
        is_background_job=True,
        detach_from_parent=True,
        flush_on_exit=True,
        input={"job_id": job_id, "filename": sanitize_source_label(filename), "byte_count": len(content)},
        metadata={"job_id": job_id},
        omit_content=True,
    ):
        return await _run_excel_ingestion_job_impl(tenant_id, user_id, agent_id, job_id, filename, content)


async def _run_excel_ingestion_job_impl(
    tenant_id: str,
    user_id: str,
    agent_id: str,
    job_id: str,
    filename: str,
    content: bytes
):
    try:
        import hashlib
        file_hash = hashlib.sha256(content).hexdigest()

        async with AsyncSessionLocal() as db:
            await db.execute(
                text("SELECT set_config('app.current_tenant', :tenant_id, false)"),
                {"tenant_id": str(tenant_id)}
            )
            
            job_service = JobService(db, tenant_id)
            kb_service = KnowledgeBaseService(db, tenant_id)
            
            from sqlalchemy import select
            from app.modules.knowledge_bases.models import KnowledgeBase
            import uuid
            
            stmt = select(KnowledgeBase).where(
                KnowledgeBase.tenant_id == uuid.UUID(tenant_id),
                KnowledgeBase.file_hash == file_hash,
                KnowledgeBase.is_active == True
            )
            res = await db.execute(stmt)
            existing_kb = res.scalars().first()
            
            if existing_kb:
                logger.info(f"Job {job_id}: Duplicate file hash {file_hash} detected. Skipping processing.")
                await job_service.update_job_progress(
                    job_id, status="completed", progress=100, current_step="Complete", kb_id=str(existing_kb.id)
                )
                return

            await job_service.update_job_progress(job_id, status="processing", progress=5, current_step="Starting ESDIP Ingestion")
            
            # Step 1: Create KB Entry First
            from app.core.s3 import S3StorageService
            s3_service = S3StorageService()
            s3_url = s3_service.get_s3_url(str(tenant_id), filename)

            kb_request = KBCreate(
                name=f"Spreadsheet: {filename}",
                description="Automated spreadsheet upload (ESDIP Extracted)",
                agent_id=uuid.UUID(agent_id),
                source="spreadsheet_upload",
                document_type="STRUCTURED_DATA",
                s3_path=s3_url,
                file_hash=file_hash
            )
            
            kb_result = await kb_service.create_knowledge_base(user_id, kb_request)
            if not kb_result.get("success"):
                await job_service.update_job_progress(job_id, status="failed", progress=10, current_step="Creating Knowledge Base", error_message="Failed to create Knowledge Base tracking row in database.")
                return
                
            kb_id = str(kb_result["data"]["kb"].id)
            await job_service.update_job_progress(job_id, status="processing", progress=20, current_step="Knowledge Base Created", kb_id=kb_id)
            
            # Step 2: Run Parquet Ingestion (Hybrid Architecture)
            import tempfile
            import os
            from app.core.parquet_ingester import ParquetIngester
            from sqlalchemy import update

            await job_service.update_job_progress(job_id, status="processing", progress=40, current_step="Streaming to Parquet via Polars")
            
            temp_fd, temp_path = tempfile.mkstemp(suffix=os.path.splitext(filename)[1])
            try:
                with os.fdopen(temp_fd, 'wb') as f:
                    f.write(content)
                dataset_name = os.path.splitext(filename)[0]
                output_path, categorical_registry, schema_registry = ParquetIngester.ingest_to_parquet(temp_path, dataset_name=dataset_name)
            finally:
                if os.path.exists(temp_path):
                    os.remove(temp_path)

            await db.execute(
                update(KnowledgeBase)
                .where(KnowledgeBase.id == uuid.UUID(kb_id))
                .values(parsed_path=dataset_name, description="excel_parquet", categorical_values=categorical_registry, dataset_schema=schema_registry)
            )
            
            # Update Neo4j KB if needed
            neo_bypass_q = """
            MATCH (kb:KnowledgeBase {id: $kb_id, tenant_id: $tenant_id})
            SET kb.parsed_path = $dataset_name, kb.description = 'excel_parquet', kb.document_category = 'dataset'
            """
            try:
                from app.core.database import Neo4jRepository
                neo4j_repo = Neo4jRepository()
                from app.core.utils import retry_neo4j_operation
                await retry_neo4j_operation(
                    lambda: neo4j_repo.execute_write(
                        neo_bypass_q,
                        {
                            "kb_id": kb_id,
                            "tenant_id": str(tenant_id),
                            "dataset_name": dataset_name
                        }
                    )
                )
            except Exception as neo_err:
                logger.warning(f"Failed to update Neo4j KB description for parquet: {neo_err}")

            await db.commit()

            # THRESHOLD-BASED DUAL INGESTION: Row-by-Row text chunks + Vector Embeddings
            try:
                import polars as pl
                df_parquet = pl.read_parquet(output_path)
                row_count = df_parquet.height
                logger.info(f"Threshold Dual-Ingestion check for job {job_id}: Dataset '{dataset_name}' has {row_count} rows.")
                
                chunks_text_list = []
                if row_count > 0:
                    if row_count <= 3000:
                        for idx, row_dict in enumerate(df_parquet.to_dicts()):
                            fields = [f"{c}: {v}" for c, v in row_dict.items() if v is not None and str(v).strip() != ""]
                            if fields:
                                chunks_text_list.append(f"[Dataset: {dataset_name} | Row {idx + 1}]\n" + " | ".join(fields))
                    else:
                        batch_size = 20
                        dicts = df_parquet.to_dicts()
                        for b_i in range(0, row_count, batch_size):
                            batch = dicts[b_i : b_i + batch_size]
                            batch_lines = []
                            for r_offset, r_data in enumerate(batch):
                                fields = [f"{c}: {v}" for c, v in r_data.items() if v is not None and str(v).strip() != ""]
                                if fields:
                                    batch_lines.append(f"Row {b_i + r_offset + 1}: " + " | ".join(fields))
                            if batch_lines:
                                chunks_text_list.append(f"[Dataset: {dataset_name} | Rows {b_i + 1} to {min(b_i + batch_size, row_count)}]\n" + "\n".join(batch_lines))

                if chunks_text_list:
                    combined_text = "\n\n---\n\n".join(chunks_text_list)
                    from app.core.llm.deepinfra_runtime import (
                        build_trusted_privacy_context,
                        privacy_request_context,
                    )

                    excel_pgw_ctx = build_trusted_privacy_context(
                        request_id=f"job-{job_id}",
                        tenant_id=tenant_id,
                        user_id=user_id,
                        session_id=f"job-{job_id}",
                        agent_id=agent_id,
                        source_module="jobs_worker",
                        purpose="excel_document_ingestion",
                    )
                    with privacy_request_context(excel_pgw_ctx):
                        await kb_service.ingest_document(
                            kb_id=kb_id,
                            document_text=combined_text,
                            source=filename,
                            parsed_path=output_path
                        )
                    logger.info(f"Dual-Ingestion successfully generated {len(chunks_text_list)} text chunks for job {job_id}.")
            except Exception as dual_err:
                logger.warning(f"Dual-Ingestion text chunking failed for job {job_id}: {dual_err}")
                
            # Trigger graph cleanup asynchronously in the background
            cleanup_corr = capture_trace_correlation(source_module="jobs_worker")
            async def run_cleanup_async(tenant_id_str: str, kb_id_str: str, trace_correlation=None):
                async with workflow_trace(
                    name="bg_excel_graph_cleanup",
                    module="graph_cleanup",
                    entry_point="background_task",
                    tenant_id=tenant_id_str,
                    session_id=f"ingestion-{kb_id_str}",
                    correlation=trace_correlation,
                    link_as_child=False,
                    is_background_job=True,
                    detach_from_parent=True,
                    flush_on_exit=True,
                    metadata={"kb_id": kb_id_str},
                    omit_content=True,
                ):
                    try:
                        logger.info(f"Background graph cleanup started for tenant {tenant_id_str} and KB {kb_id_str}...")
                        from app.core.graph_cleanup import GraphCleanupService
                        cleanup_service = GraphCleanupService(tenant_id=tenant_id_str, kb_id=kb_id_str)
                        stats = await cleanup_service.cleanup_graph()
                        logger.info(f"Background graph cleanup completed for tenant {tenant_id_str} and KB {kb_id_str}: {stats}")
                    except Exception as cleanup_err:
                        logger.error(f"Background graph cleanup failed for tenant {tenant_id_str} and KB {kb_id_str}: {cleanup_err}", exc_info=True)

            asyncio.create_task(run_cleanup_async(str(tenant_id), kb_id, trace_correlation=cleanup_corr))

            # Step 3: Generate Semantic Summary
            await job_service.update_job_progress(job_id, status="processing", progress=90, current_step="Generating semantic summary")
            try:
                from app.modules.knowledge_bases.kb_summary import generate_kb_summary_embedding
                await generate_kb_summary_embedding(kb_id, db)
            except Exception as summary_err:
                logger.error(f"Job {job_id}: Failed to generate semantic summary for KB {kb_id}: {summary_err}")
                # Intentional non-blocking behavior: A KB left with summary_embedding=None will still work via FileRouter's exact-identifier fallback tier.

            await job_service.update_job_progress(job_id, status="completed", progress=100, current_step="Complete")
            logger.info(f"Job {job_id}: Parquet hybrid ingestion successfully completed!")

    except (Exception, asyncio.CancelledError) as e:
        logger.error(f"Job {job_id}: Unexpected error in Excel job: {e}", exc_info=True)
        try:
            async with AsyncSessionLocal() as db:
                await db.execute(
                    text("SELECT set_config('app.current_tenant', :tenant_id, false)"),
                    {"tenant_id": str(tenant_id)}
                )
                job_service = JobService(db, tenant_id)
                await job_service.update_job_progress(job_id, status="failed", error_message=f"Internal Server Error: {str(e)}")
        except Exception as rollback_err:
            logger.error(f"Job {job_id}: Failed to update job status on error: {rollback_err}")

async def run_url_ingestion_job(
    tenant_id: str,
    user_id: str,
    agent_id: str,
    job_id: str,
    url: str,
    crawl_type: str,
    trace_correlation=None,
):
    """
    Background task for extracting and ingesting a URL.
    Updates the ProcessingJob table with progress.
    """
    async with workflow_trace(
        name="bg_url_ingestion_job",
        module="jobs_worker",
        entry_point="background_task",
        tenant_id=str(tenant_id),
        user_id=str(user_id),
        agent_id=str(agent_id),
        session_id=f"job-{job_id}",
        request_id=f"job-{job_id}",
        correlation=trace_correlation,
        link_as_child=False,
        is_background_job=True,
        detach_from_parent=True,
        flush_on_exit=True,
        input={"job_id": job_id, "url": sanitize_source_label(url), "crawl_type": crawl_type},
        metadata={"job_id": job_id, "crawl_type": crawl_type},
        omit_content=True,
    ):
        return await _run_url_ingestion_job_impl(tenant_id, user_id, agent_id, job_id, url, crawl_type)


async def _run_url_ingestion_job_impl(
    tenant_id: str,
    user_id: str,
    agent_id: str,
    job_id: str,
    url: str,
    crawl_type: str
):
    kb_id = None
    try:
        async with AsyncSessionLocal() as db:
            await db.execute(
                text("SELECT set_config('app.current_tenant', :tenant_id, false)"),
                {"tenant_id": str(tenant_id)}
            )
            job_service = JobService(db, tenant_id)
            
            await job_service.update_job_progress(job_id, status="processing", progress=5, current_step="Crawling URL")
            
            # Step 1: Crawl URL
            from app.modules.knowledge_bases.services.scraper_service import ScraperService
            logger.info(f"Job {job_id}: Starting crawl for {url}")
            try:
                documents = await ScraperService.extract_website_content(
                    url=url,
                    crawl_type=crawl_type,
                    proxy_mode="default"
                )
                if not documents:
                    await job_service.update_job_progress(job_id, status="failed", progress=10, current_step="Crawling URL", error_message="Failed to extract content from URL.")
                    return
                
                # Pass documents directly to preserve page boundaries and avoid cross-deduplication
            except Exception as e:
                logger.error(f"Job {job_id}: Crawl failed: {e}")
                await job_service.update_job_progress(job_id, status="failed", progress=10, current_step="Crawling URL", error_message=f"Failed to crawl URL: {str(e)}")
                return



            await job_service.update_job_progress(job_id, status="processing", progress=30, current_step="Creating Knowledge Base Entry")

            # Step 2: Create KB Entry
            kb_service = KnowledgeBaseService(db, tenant_id)
            kb_request = KBCreate(
                name=f"Web: {url}",
                description="Crawled web source",
                agent_id=uuid.UUID(agent_id),
                source="url_crawl"
            )
            
            kb_result = await kb_service.create_knowledge_base(user_id, kb_request)
            if not kb_result.get("success"):
                await job_service.update_job_progress(job_id, status="failed", progress=40, current_step="Creating Knowledge Base Entry", error_message="Failed to create Knowledge Base tracking row in database.")
                return
                
            kb_id = str(kb_result["data"]["kb"].id)
            await job_service.update_job_progress(job_id, status="processing", progress=40, current_step="Knowledge Base Created", kb_id=kb_id)
            
            # Step 3: Ingest Document (Chunking + Embeddings + Neo4j)
            await job_service.update_job_progress(job_id, status="processing", progress=60, current_step="Chunking and Graph Extraction")
            
            from app.core.llm.deepinfra_runtime import (
                build_trusted_privacy_context,
                privacy_request_context,
            )

            url_pgw_ctx = build_trusted_privacy_context(
                request_id=f"job-{job_id}",
                tenant_id=tenant_id,
                user_id=user_id,
                session_id=f"job-{job_id}",
                agent_id=agent_id,
                source_module="jobs_worker",
                purpose="url_document_ingestion",
            )
            with privacy_request_context(url_pgw_ctx):
                ingest_result = await kb_service.ingest_document(
                    kb_id=kb_id, 
                    document_text="", 
                    documents_list=documents
                )

            if not ingest_result.get("success"):
                error_msg = ingest_result.get("error", "Unknown ingestion error")
                await job_service.update_job_progress(job_id, status="failed", progress=80, current_step="Extracting Knowledge", error_message=error_msg)
                try:
                    logger.info(f"Job {job_id}: Ingestion failed. Cleaning up KnowledgeBase {kb_id}.")
                    await kb_service.delete_kb(kb_id, user_id=user_id)
                except Exception as cleanup_err:
                    logger.error(f"Job {job_id}: Failed to clean up KnowledgeBase {kb_id} after ingestion failure: {cleanup_err}")
                return
                
            # Step 4: Generate Semantic Summary
            await job_service.update_job_progress(job_id, status="processing", progress=90, current_step="Generating semantic summary")
            try:
                from app.modules.knowledge_bases.kb_summary import generate_kb_summary_embedding
                await generate_kb_summary_embedding(kb_id, db)
            except Exception as summary_err:
                logger.error(f"Job {job_id}: Failed to generate semantic summary for KB {kb_id}: {summary_err}")
                # Intentional non-blocking behavior: A KB left with summary_embedding=None will still work via FileRouter's exact-identifier fallback tier.

            # Success!
            await job_service.update_job_progress(job_id, status="completed", progress=100, current_step="Complete")
            logger.info(f"Job {job_id}: URL ingestion successfully completed!")

    except (Exception, asyncio.CancelledError) as e:
        logger.error(f"Job {job_id}: Unexpected error: {e}", exc_info=True)
        try:
            async with AsyncSessionLocal() as db:
                await db.execute(
                    text("SELECT set_config('app.current_tenant', :tenant_id, false)"),
                    {"tenant_id": str(tenant_id)}
                )
                job_service = JobService(db, tenant_id)
                await job_service.update_job_progress(job_id, status="failed", error_message=f"Internal Server Error: {str(e)}")
                if kb_id:
                    try:
                        kb_service = KnowledgeBaseService(db, tenant_id)
                        await kb_service.delete_kb(kb_id, user_id=user_id)
                    except Exception as cleanup_err:
                        pass
        except Exception as rollback_err:
            pass
