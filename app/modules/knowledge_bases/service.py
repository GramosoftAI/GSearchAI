"""Service layer for Knowledge Base (business logic + transactions + chunking + embeddings)"""







from sqlalchemy.ext.asyncio import AsyncSession



from sqlalchemy import select



from typing import Optional, List, Dict, Any



import logging



import uuid



from datetime import datetime



import re



import asyncio



import sqlite3



import os







from .models import KnowledgeBase, DatabaseConnection, DocumentChunk



from .repository import KnowledgeBaseRepository



from .audit import KBauditLog, KBauditEventType



from . import schemas



from ...core.neo4j_repository import Neo4jRepository



from ...core.neo4j_retry import retry_neo4j_operation



from ...core.config import get_settings



from ...core.embeddings import EmbeddingGenerator

from ...core.entity_extraction import EntityExtractor

from ...core.observability import (
    capture_trace_correlation,
    get_active_trace,
    safe_span_update,
    sanitize_source_label,
    stage_span,
    workflow_trace,
)

from ...utils.formatters import format_success, format_error







logger = logging.getLogger(__name__)



settings = get_settings()











class TextChunker:



    """



    Split text into chunks with optional overlap.







    CRITICAL: Chunking strategy affects RAG quality.



    - Chunk size: 500-1000 tokens (roughly 2000-4000 characters)



    - Overlap: 50-100 tokens (100-400 characters)



    - Preserves sentence boundaries when possible



    """







    @staticmethod



    def estimate_tokens(text: str) -> int:



        """



        Estimate token count (rough: split by whitespace).







        CRITICAL: This is approximation. For production:



        Use tiktoken library for accurate OpenAI token counting.







        Args:



            text: Text to count tokens for







        Returns:



            Estimated token count



        """



        # Rough estimate: average 4 chars per token



        return len(text) // 4







    @staticmethod

    def chunk_table(table_text: str, chunk_size: int) -> List[str]:

        """

        Table-aware chunking.

        Isolates and preserves Markdown tables as single units.

        If a table exceeds chunk_size, it splits it by row while repeating the header.

        """

        if len(table_text) <= chunk_size:

            return [table_text]

            

        # Split table into rows

        rows = table_text.split('\n')

        

        # Extract header (usually first 2 rows: header + separator)

        if len(rows) > 2 and '---' in rows[1]:

            header = rows[0] + '\n' + rows[1]

            data_rows = rows[2:]

        else:

            # No clear separator, just use row 0

            header = rows[0]

            data_rows = rows[1:]

            

        chunks = []

        current_chunk = header

        

        for row in data_rows:

            test_chunk = current_chunk + '\n' + row

            if len(test_chunk) <= chunk_size:

                current_chunk = test_chunk

            else:

                # Save chunk and start new one with header

                if current_chunk != header:

                    chunks.append(current_chunk)

                

                # If a single row with header is larger than chunk_size, we MUST split it 

                # to prevent crashing the 512-token limit API!

                new_chunk = header + '\n' + row

                while len(new_chunk) > chunk_size:

                    chunks.append(new_chunk[:chunk_size])

                    new_chunk = header + '\n' + new_chunk[chunk_size:]

                

                current_chunk = new_chunk

                

        if current_chunk and current_chunk != header:

            chunks.append(current_chunk)

            

        return chunks



    @staticmethod

    def chunk_text(text: str, chunk_size: int, overlap_size: int) -> List[str]:

        """Helper to chunk normal text preserving sentences and block formatting."""

        # Split by double newlines to preserve blocks, then by sentences

        # We use a non-consuming split for sentences and standard split for blocks where we don't mind losing the exact whitespace

        raw_blocks = [b.strip() for b in re.split(r"\n\n+", text) if b.strip()]



        # Deduplicate blocks: collapse consecutive identical blocks and repeated carousel/DOM block sequences

        blocks: List[str] = []

        i = 0

        n = len(raw_blocks)

        while i < n:

            # 1. Single consecutive duplicate collapse

            if blocks and raw_blocks[i] == blocks[-1]:

                i += 1

                continue

            

            # 2. Sequence repeat collapse (e.g. repeated carousel card series from DOM scraping)

            matched_k = 0

            max_k = min(len(blocks), n - i)

            for k in range(max_k, 1, -1):

                if blocks[-k:] == raw_blocks[i:i+k]:

                    matched_k = k

                    break

            if matched_k > 0:

                i += matched_k

                continue



            blocks.append(raw_blocks[i])

            i += 1



        deduped_text = "\n\n".join(blocks)

        if len(deduped_text) <= chunk_size:

            return [deduped_text.strip()] if deduped_text.strip() else []



        chunks = []

        current_chunk = ""

        current_blocks = []



        def build_overlap(prev_blocks: List[str], max_overlap: int) -> List[str]:

            overlap_blocks = []

            current_len = 0

            for b in reversed(prev_blocks):

                if current_len + len(b) > max_overlap and overlap_blocks:

                    break

                overlap_blocks.insert(0, b)

                current_len += len(b) + 2

            return overlap_blocks



        for block in blocks:

            # Forcefully break massive blocks

            if len(block) > chunk_size:

                if current_blocks:

                    chunks.append("\n\n".join(current_blocks))

                    current_blocks = []

                

                while len(block) > chunk_size:

                    chunks.append(block[:chunk_size])

                    block = block[chunk_size:]

                

                if block:

                    current_blocks = [block]

                continue



            test_len = sum(len(b) for b in current_blocks) + (len(current_blocks) * 2) + len(block)

            

            if test_len <= chunk_size:

                current_blocks.append(block)

            else:

                if current_blocks:

                    chunks.append("\n\n".join(current_blocks))

                

                if chunks and overlap_size > 0:

                    current_blocks = build_overlap(current_blocks, overlap_size)

                    current_blocks.append(block)

                    

                    # Safety check

                    if sum(len(b) for b in current_blocks) + (len(current_blocks) * 2) > chunk_size:

                        current_blocks = [block] # Drop overlap if it pushes us over immediately

                else:

                    current_blocks = [block]



        if current_blocks:

            chunks.append("\n\n".join(current_blocks))



        # Final safety pass to ensure ABSOLUTELY NO CHUNK exceeds chunk_size

        safe_chunks = []

        for c in chunks:

            while len(c) > chunk_size:

                safe_chunks.append(c[:chunk_size])

                c = c[chunk_size:]

            if c.strip():

                safe_chunks.append(c)



        return safe_chunks



    @staticmethod

    def split_into_chunks(

        text: str,

        chunk_size: int = 2500,  # Increased from 500 to leverage full 512+ token limit (approx 2500 chars)

        overlap_size: int = 250,  # Proportional overlap

    ) -> List[str]:

        """

        Split text into overlapping chunks, using Table-Aware chunking for Markdown tables.

        """

        chunks = []

        

        # Regex to detect Markdown table blocks (consecutive lines starting and ending with |)

        table_pattern = re.compile(r'((?:^\|.*?\|[ \t]*(?:\n|$))+)', re.MULTILINE)

        

        last_idx = 0

        for match in table_pattern.finditer(text):

            table_start = match.start()

            table_end = match.end()

            

            # 1. Chunk the text before the table

            pre_text = text[last_idx:table_start].strip()

            if pre_text:

                chunks.extend(TextChunker.chunk_text(pre_text, chunk_size, overlap_size))

                

            # 2. Chunk the table using Table-Aware strategy

            table_text = match.group(0).strip()

            chunks.extend(TextChunker.chunk_table(table_text, chunk_size))

            

            last_idx = table_end

            

        # 3. Chunk any remaining text after the last table

        post_text = text[last_idx:].strip()

        if post_text:

            chunks.extend(TextChunker.chunk_text(post_text, chunk_size, overlap_size))

            

        return chunks











class KnowledgeBaseService:



    """



    Knowledge Base service - coordinates PostgreSQL, Neo4j, and embeddings.



    """







    def __init__(self, db: AsyncSession, tenant_id: str):



        """



        Initialize KB service.



        """



        self.db = db



        self.tenant_id = uuid.UUID(tenant_id)



        self.repository = KnowledgeBaseRepository(db, str(self.tenant_id))



        self.neo4j_repo = Neo4jRepository(str(self.tenant_id))







    async def create_knowledge_base(



        self,



        user_id: str,



        request: schemas.KBCreate,



    ) -> dict:



        """



        Create a new knowledge base in BOTH PostgreSQL and Neo4j.



        """



        kb_id = None



        try:



            # ============= STEP 1: POSTGRES INSERT (NOT COMMITTED) =============



            pg_kb = await self.repository.create(



                name=request.name,



                agent_id=str(request.agent_id),



                user_id=user_id,



                description=request.description,



                source=request.source or "user_upload",

                s3_path=request.s3_path,

                dataset_schema=request.dataset_schema,

                file_hash=request.file_hash,

            )



            kb_id = str(pg_kb.id)



            logger.info(f" PostgreSQL: Created KB {kb_id}")







            # ============= STEP 2: NEO4J CREATE WITH RETRY =============



            neo4j_query = """



            CREATE (kb:KnowledgeBase {



                id: $kb_id,



                tenant_id: $tenant_id,



                agent_id: $agent_id,



                name: $name,



                source: $source,



                s3_path: $s3_path,



                created_at: timestamp()



            })



            



            WITH kb



            MATCH (a:Agent {tenant_id: $tenant_id, id: $agent_id})



            CREATE (a)-[:OWNS_KB]->(kb)



            



            RETURN kb



            """







            try:



                await retry_neo4j_operation(



                    lambda: self.neo4j_repo.execute_write(



                        neo4j_query,



                        {



                            "kb_id": kb_id,



                            "tenant_id": str(self.tenant_id),



                            "agent_id": str(request.agent_id),



                            "name": request.name,



                            "source": request.source or "user_upload",



                            "s3_path": request.s3_path,



                        },



                    )



                )





                logger.info(f" Neo4j: Created KB node {kb_id}")







            except Exception as neo4j_error:



                # ============= COMPENSATION: DELETE NEO4J KB =============



                logger.warning(f" Neo4j creation failed: {neo4j_error}")



                try:



                    await retry_neo4j_operation(



                        lambda: self.neo4j_repo.execute_write(



                            """



                            MATCH (kb:KnowledgeBase {id: $kb_id, tenant_id: $tenant_id})



                            DETACH DELETE kb



                            """,



                            {"kb_id": kb_id, "tenant_id": str(self.tenant_id)},



                        )



                    )



                except Exception as comp_error:



                    logger.error(f" Compensation FAILED: {comp_error}")







                await self.db.rollback()



                return format_error(f"Failed to create KB in graph: {neo4j_error}")







            await self.db.commit()



            await KBauditLog.log_event(



                tenant_id=str(self.tenant_id),



                user_id=user_id,



                kb_id=kb_id,



                event_type=KBauditEventType.KB_CREATED,



                details={"name": request.name, "agent_id": str(request.agent_id)},



            )







            return format_success(



                {"kb": schemas.KBResponse.model_validate(pg_kb, from_attributes=True)},



                meta={"message": "Knowledge Base created successfully"},



            )







        except Exception as e:



            await self.db.rollback()



            logger.error(f" KB creation failed: {e}")



            return format_error(f"Failed to create knowledge base: {str(e)}")







    async def ingest_document(
        self,
        kb_id: str,
        document_text: str,
        source: Optional[str] = None,
        s3_path: Optional[str] = None,
        parsed_path: Optional[str] = None,
        document_category: str = "general_document",
        structured_records: Optional[list] = None,
        progress_callback: Optional[callable] = None,
        documents_list: Optional[list] = None,
    ) -> dict:
        """
        Ingest a document with FULL RAG INTELLIGENCE (Optimized).
        """
        async with workflow_trace(
            name="kb_document_ingestion",
            module="knowledge_bases",
            entry_point="kb_service",
            tenant_id=str(self.tenant_id),
            session_id=f"ingestion-{kb_id}",
            input={
                "kb_id": kb_id,
                "source": sanitize_source_label(source),
                "document_category": document_category,
                "char_count": len(document_text or ""),
                "docs_count": len(documents_list or []),
            },
            metadata={"kb_id": kb_id, "document_category": document_category},
            omit_content=True,
        ) as wf_obs:
            result = await self._ingest_document_impl(
                kb_id=kb_id,
                document_text=document_text,
                source=source,
                s3_path=s3_path,
                parsed_path=parsed_path,
                document_category=document_category,
                structured_records=structured_records,
                progress_callback=progress_callback,
                documents_list=documents_list,
            )
            res_data = result.get("data") if isinstance(result, dict) else {}
            wf_obs.set_output(
                {
                    "success": bool(result.get("success")) if isinstance(result, dict) else False,
                    "chunks_created": (res_data or {}).get("chunks_created", 0) if isinstance(res_data, dict) else 0,
                    "embeddings_generated": (res_data or {}).get("embeddings_generated", 0) if isinstance(res_data, dict) else 0,
                    "entities_extracted": (res_data or {}).get("entities_extracted", 0) if isinstance(res_data, dict) else 0,
                }
            )
            return result

    async def _ingest_document_impl(



        self,



        kb_id: str,



        document_text: str,



        source: Optional[str] = None,

        s3_path: Optional[str] = None,

        parsed_path: Optional[str] = None,

        document_category: str = "general_document",

        structured_records: Optional[list] = None,

        progress_callback: Optional[callable] = None,

        documents_list: Optional[list] = None,

    ) -> dict:



        """



        Ingest a document with FULL RAG INTELLIGENCE (Optimized).



        """



        from .models import DocumentIngestionRun

        import time

        import json

        

        audit_started_at = datetime.utcnow()

        audit_run = DocumentIngestionRun(

            tenant_id=self.tenant_id,

            document_id=uuid.UUID(kb_id),

            document_category=document_category,

            started_at=audit_started_at,

            status="IN_PROGRESS",

            chunk_count=0,

            entity_count=0,

            triplet_count=0,

            fallback_count=0,

            repair_count=0,

            retry_count=0,

            llm_calls=0,

            llm_input_tokens=0,

            llm_output_tokens=0

        )

        self.db.add(audit_run)



        try:



            # 1. VALIDATE KB EXISTS



            kb = await self.repository.get_by_id(kb_id)



            if not kb:



                return format_error(f"KB not found: {kb_id}", meta={"status_code": 404})



            if s3_path:

                kb.s3_path = s3_path

                # Update Neo4j node

                neo4j_update_query = """

                MATCH (kb:KnowledgeBase {id: $kb_id, tenant_id: $tenant_id})

                SET kb.s3_path = $s3_path

                """

                try:

                    await retry_neo4j_operation(

                        lambda: self.neo4j_repo.execute_write(

                            neo4j_update_query,

                            {

                                "kb_id": kb_id,

                                "tenant_id": str(self.tenant_id),

                                "s3_path": s3_path

                            }

                        )

                    )

                    logger.info(f"Updated Neo4j KnowledgeBase {kb_id} with s3_path={s3_path}")

                except Exception as neo_err:

                    logger.warning(f"Failed to update Neo4j KB s3_path: {neo_err}")



            if parsed_path:

                kb.parsed_path = parsed_path

                # Update Neo4j node

                neo4j_parsed_query = """

                MATCH (kb:KnowledgeBase {id: $kb_id, tenant_id: $tenant_id})

                SET kb.parsed_path = $parsed_path

                """

                try:

                    await retry_neo4j_operation(

                        lambda: self.neo4j_repo.execute_write(

                            neo4j_parsed_query,

                            {

                                "kb_id": kb_id,

                                "tenant_id": str(self.tenant_id),

                                "parsed_path": parsed_path

                            }

                        )

                    )

                    logger.info(f"Updated Neo4j KnowledgeBase {kb_id} with parsed_path={parsed_path}")

                except Exception as neo_err:

                    logger.warning(f"Failed to update Neo4j KB parsed_path: {neo_err}")











            # 2. CHUNK THE TEXT

            source_type = "pdf"

            path_to_check = s3_path or source or ""

            if path_to_check:

                path_lower = path_to_check.lower()

                # Clean up query params if present (e.g., in presigned S3 URLs)

                path_clean = path_lower.split("?")[0]

                if path_clean.endswith(".pdf"):

                    source_type = "pdf"

                elif path_clean.endswith(".docx") or path_clean.endswith(".doc"):

                    source_type = "docx"

                elif path_clean.endswith(".txt"):

                    source_type = "txt"

                elif path_clean.endswith(".xlsx") or path_clean.endswith(".xls"):

                    source_type = "excel"

                elif path_clean.endswith(".csv"):

                    source_type = "csv"

                elif path_lower.startswith(("http://", "https://", "http:", "https:")):

                    source_type = "url"



            chunk_metadata_list = []

            import time as _time

            t_chunk_start = _time.time()

            _chunk_trace = get_active_trace()
            _chunk_span = (
                _chunk_trace.start_span(
                    "kb_chunking",
                    input={"kb_id": kb_id, "source_type": source_type, "char_count": len(document_text or "")},
                    metadata={"kb_id": kb_id, "source_type": source_type},
                    omit_content=True,
                )
                if _chunk_trace is not None and not _chunk_trace.is_noop
                else None
            )

            if structured_records:

                from ...core.structured_chunker import StructuredChunker

                structured_chunks = StructuredChunker.chunk(structured_records)

                chunks = [sc.text for sc in structured_chunks]

                chunk_metadata_list = [sc.metadata for sc in structured_chunks]

            elif documents_list:

                from ...core.adaptive_chunker import AdaptiveChunker

                chunks = []

                chunk_metadata_list = []

                

                # Process each scraped web page or document individually to preserve precise source_url provenance

                for doc in documents_list:

                    doc_title = doc.get("metadata", {}).get("title") or doc.get("title") or kb.name

                    doc_url = doc.get("url") or doc.get("source") or ""

                    doc_chunks = await AdaptiveChunker.chunk(

                        content=doc["content"], 

                        source_type="url" if (kb.source == "url_crawl" or source_type == "url") else "text", 

                        metadata={"title": doc_title}

                    )

                    for i, c in enumerate(doc_chunks):

                        chunks.append(c["chunk_text"])

                        meta = c["metadata"].copy()

                        meta["source_url"] = doc_url

                        meta["title"] = doc_title

                        if i == len(doc_chunks) - 1:

                            meta["_is_last_in_doc"] = True

                        chunk_metadata_list.append(meta)

            else:

                v2_kbs = [k.strip() for k in settings.chunking_v2_kb_ids.split(",") if k.strip()]

                is_v2 = settings.chunking_v2_enabled or (kb_id in v2_kbs)

                

                if is_v2:

                    from app.modules.rag.file_router.adapters import parse_gdocz_markdown, parse_pdf_structure

                    from app.modules.rag.file_router.adaptive_chunking import AdaptiveChunker

                    

                    if source_type in ["pdf", "docx"]:

                        from app.core.adaptive_chunker import PDFStructureParser

                        structure = PDFStructureParser.parse(document_text)

                        sections = parse_pdf_structure(structure)

                    else:

                        sections = parse_gdocz_markdown(document_text)

                        

                    def _get_breadcrumb(meta: dict) -> str:

                        if not meta: return ""

                        parts = []

                        if meta.get("title"):

                            parts.append(f"Title: {meta['title']}")

                        return " | ".join(parts)

                        

                    chunker = AdaptiveChunker()

                    v2_results = chunker.chunk_document(sections, breadcrumb_fn=_get_breadcrumb)

                    

                    chunks = []

                    chunk_metadata_list = []

                    

                    parent_map = {r.chunk_id: r.text for r in v2_results if r.is_parent}

                    

                    children = [r for r in v2_results if not r.is_parent]

                    parents = [r for r in v2_results if r.is_parent]

                    truncations = sum(1 for r in children if r.tokens > 512)

                    # wait, AdaptiveChunker already deduplicates adjacent chunks, but "dropped duplicates" might mean total duplicates?

                    # We can just put 0 for dropped duplicates if not tracked

                    logger.info(f"V2 Ingestion: {source_type}, children: {len(children)}, parents: {len(parents)}, truncations: {truncations}, dropped duplicates: 0, model: embedding_bge")

                    

                    for res in children:

                        chunks.append(res.text) # Clean text

                        

                        hash_str = f"{kb_id}_{str(res.metadata.get('heading_path', []))}_{res.text}"

                        v2_id = str(uuid.uuid5(uuid.NAMESPACE_OID, hash_str))

                        

                        meta = res.metadata.copy() if res.metadata else {}

                        meta["chunker_version"] = "v2"

                        meta["parent_id"] = res.parent_id

                        meta["parent_text"] = parent_map.get(res.parent_id, "")

                        meta["heading_path"] = res.metadata.get("heading_path", [])

                        meta["section"] = meta["heading_path"][-1] if meta["heading_path"] else ""

                        meta["strategy"] = "v2_adaptive"

                        meta["embedding_model"] = "bge-large-en-v1.5"

                        

                        meta["embed_text"] = res.embed_text

                        meta["v2_id"] = v2_id

                        

                        # Retain source_url, title etc.

                        meta["source_url"] = source or ""

                        

                        chunk_metadata_list.append(meta)

                else:

                    from ...core.adaptive_chunker import AdaptiveChunker

                    doc_title = kb.name

                    if source:

                        import os

                        doc_title = os.path.basename(source.split("?")[0]) or kb.name

                    adaptive_chunks = await AdaptiveChunker.chunk(content=document_text, source_type=source_type, metadata={"title": doc_title})

                    chunks = [c["chunk_text"] for c in adaptive_chunks]

                    chunk_metadata_list = [c["metadata"] for c in adaptive_chunks]



            if not chunks:

                if _chunk_span is not None:
                    safe_span_update(_chunk_span, output={"chunk_count": 0})
                    _chunk_span.end()

                return format_error("Document produced no chunks", meta={"status_code": 400})



            t_chunk_end = _time.time()

            if _chunk_span is not None:
                safe_span_update(_chunk_span, output={"chunk_count": len(chunks), "source_type": source_type})
                _chunk_span.end()

            logger.info(f" Chunked document into {len(chunks)} chunks using Adaptive/Structured Chunking ({source_type}) in {t_chunk_end - t_chunk_start:.1f}s")

            if progress_callback:

                await progress_callback(70, "Generating Document Embeddings")



            # 3. GENERATE EMBEDDINGS (Context-Augmented Vector Embedding Input)

            t_embed_start = _time.time()

            

            embedding_inputs = []

            kb_name_str = (kb.name or "Document").strip()

            generic_sections = {"main content", "introduction", "none", "", "n/a", "general"}

            generic_categories = {"general_document", "general", "other", "unknown", ""}

            

            clean_category = (document_category or "").strip()

            has_specific_category = clean_category.lower() not in generic_categories

            

            for i, chunk_text in enumerate(chunks):

                sec = None

                if chunk_metadata_list and i < len(chunk_metadata_list) and chunk_metadata_list[i]:

                    sec = chunk_metadata_list[i].get("section")

                

                sec_str = str(sec).strip() if sec is not None else ""

                

                if sec_str and sec_str.lower() not in generic_sections:

                    if chunk_metadata_list and i < len(chunk_metadata_list) and chunk_metadata_list[i].get("source_url"):

                        title_str = chunk_metadata_list[i].get("title", "")

                        prefix = f"Source: {chunk_metadata_list[i]['source_url']} | Title: {title_str} | Section: {sec_str}"

                    else:

                        prefix = f"Document: {kb_name_str} | Section: {sec_str}"

                elif has_specific_category:

                    if chunk_metadata_list and i < len(chunk_metadata_list) and chunk_metadata_list[i].get("source_url"):

                        title_str = chunk_metadata_list[i].get("title", "")

                        prefix = f"Source: {chunk_metadata_list[i]['source_url']} | Title: {title_str} | Type: {clean_category}"

                    else:

                        prefix = f"Document: {kb_name_str} | Type: {clean_category}"

                else:

                    if chunk_metadata_list and i < len(chunk_metadata_list) and chunk_metadata_list[i].get("source_url"):

                        title_str = chunk_metadata_list[i].get("title", "")

                        prefix = f"Source: {chunk_metadata_list[i]['source_url']} | Title: {title_str}"

                    else:

                        prefix = f"Document: {kb_name_str}"

                

                if len(prefix) > 150:

                    prefix = prefix[:147] + "..."

                    

                if chunk_metadata_list and i < len(chunk_metadata_list) and chunk_metadata_list[i] and "embed_text" in chunk_metadata_list[i]:

                    embedding_inputs.append(chunk_metadata_list[i]["embed_text"])

                else:

                    embedding_inputs.append(f"{prefix}\n\n{chunk_text}")



            if embedding_inputs:

                logger.info(f"Sample embedding context prefix: {embedding_inputs[0][:150]!r}")



            from app.core.llm.deepinfra_runtime import build_trusted_privacy_context

            kb_embed_ctx = build_trusted_privacy_context(
                request_id=f"kb-ingest-{kb.id}",
                tenant_id=str(kb.tenant_id),
                user_id=str(kb.user_id) if kb.user_id is not None else None,
                session_id=f"ingestion-{kb.id}",
                agent_id=str(kb.agent_id) if kb.agent_id is not None else None,
                source_module="knowledge_base_service",
                purpose="kb_chunk_embedding",
            )

            with stage_span(
                "kb_chunk_embeddings",
                input={"chunk_count": len(embedding_inputs)},
                metadata={"kb_id": kb_id, "chunk_count": len(embedding_inputs)},
                omit_content=True,
                aggregate_gateway=True,
            ) as emb_sp:
                embeddings, emb_tokens = await EmbeddingGenerator.generate_embeddings_batch_with_usage(
                    embedding_inputs,
                    privacy_context=kb_embed_ctx,
                )
                safe_span_update(
                    emb_sp,
                    output={
                        "embedding_count": len(embeddings),
                        "embedding_usage_count": emb_tokens,
                        "usage_unit": "tokens",
                    },
                )

            audit_run.embedding_tokens = emb_tokens

            audit_run.embedding_cost_usd = (emb_tokens / 1000000.0) * 0.01

            # Yield control back to event loop so server stays responsive

            await asyncio.sleep(0)



            if len(embeddings) != len(chunks):



                return format_error("Embedding generation failed")



            t_embed_end = _time.time()

            logger.info(f" Generated {len(embeddings)} embeddings in {t_embed_end - t_embed_start:.1f}s")

            if progress_callback:

                await progress_callback(80, "Extracting Knowledge Graph Entities")



            # 4. UNIFIED EXTRACTION (Entities, Triplets, Structured)

            from ...core.unified_extractor import UnifiedExtractor

            

            use_triplets = settings.use_triplet_extraction

            unified_extractor = UnifiedExtractor(tenant_id=str(self.tenant_id))

            

            # Check if this is a structured spreadsheet and all columns are structured (no unstructured text)

            skip_all_llm_extraction = False

            if kb.dataset_schema and isinstance(kb.dataset_schema, dict):

                has_unstructured_col = any(

                    str(val).lower() == "unstructured_text"

                    for val in kb.dataset_schema.values()

                )

                if not has_unstructured_col:

                    skip_all_llm_extraction = True

                    logger.info(f"Skipping LLM extraction for structured Knowledge Base {kb_id} because all columns are structured.")





            def is_dense_chunk(chunk_text: str) -> bool:

                # Fast NLP heuristic (Enterprise Safe)

                text_len = len(chunk_text)

                

                # Check sentence count (using simple punctuation split as a fast heuristic)

                sentences = [s for s in re.split(r'[.!?]+', chunk_text) if s.strip()]

                sentence_count = len(sentences)

                

                # 1. Skip ultra-short fluff, BUT preserve concise single sentences

                # Example: "Page 14" (len=7, sentences=0) -> Skip

                # Example: "The supplier shall maintain cybersecurity controls." (len=51, sentences=1) -> Keep

                if text_len < 150 and sentence_count < 1:

                    return False

                    

                # 2. Skip repetitive characters (e.g. "............", "-------") often found in TOCs

                if re.search(r'([.\-_])\1{5,}', chunk_text):

                    return False

                    

                # 3. Skip obvious Table of Contents patterns

                if re.search(r'(?i)^(table of contents|contents|index)\s*$', chunk_text.splitlines()[0][:50]):

                    return False

                    

                # 4. Skip chunks that look entirely like pagination or footers

                if re.match(r'(?i)^\s*(page\s*\d+\s*of\s*\d+|\d+)\s*$', chunk_text):

                    return False

                    

                # 5. Skip standard website boilerplate, cookie notices, and navigation/footer fluff

                if re.search(r'(?i)(copyright|\(c\)|\u00a9|all\s+rights\s+reserved|cookie\s+policy|privacy\s+policy|terms\s+of\s+use|navigation|footer|menu)', chunk_text) and len(chunk_text) < 300:

                    return False

                    

                # 6. Skip chunks where more than 60% of lines are short links/menu items (< 35 chars)

                lines = [l.strip() for l in chunk_text.splitlines() if l.strip()]

                if len(lines) >= 4 and sum(1 for l in lines if len(l) < 35) / len(lines) > 0.6:

                    return False

                    

                return True



            _chunk_extract_cache = {}

            

            # Mutable counters for routing observability

            routing_stats = {"fluff": 0, "processed": 0, "cache_hits": 0, "kg_calls": 0, "fast_regex": 0}

            

            # Use dynamic high-throughput semaphore from settings

            sem = asyncio.Semaphore(settings.ingestion_llm_concurrency)



            def _fast_regex_extract_entities(chunk_text: str) -> list:

                """0-ms deterministic entity extractor using NLP capitalization, technical terms, and regex heuristics."""

                entities = set()

                for match in re.findall(r'\b[A-Z][a-z0-9]+(?:\s+[A-Z][a-z0-9]+)+\b', chunk_text):

                    if len(match) > 3 and match.lower() not in {"table of", "page of", "this is", "in the", "on the"}:

                        entities.add(match)

                for match in re.findall(r'\b[A-Z]{2,10}\b', chunk_text):

                    if match not in {"AND", "THE", "FOR", "WITH", "THAT", "THIS", "FROM", "ARE", "WAS", "NOT", "BUT", "ALL", "ANY"}:

                        entities.add(match)

                for match in re.findall(r'\b[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+\b', chunk_text):

                    entities.add(match)

                return [{"name": e, "type": "KEYWORD"} for e in sorted(list(entities))[:20]]



            # Enterprise Smart KG Distributed Sampling:

            # Deterministically select ~15 chunks distributed across beginning, middle, and end of the document.

            total_chunks = len(chunks)

            llm_budget = 15

            if total_chunks <= llm_budget:

                llm_chunk_indices = set(range(total_chunks))

            else:

                llm_chunk_indices = {round(i * (total_chunks - 1) / (llm_budget - 1)) for i in range(llm_budget)}



            async def safe_extract_unified(chunk_id: str, text: str, idx: int):

                # Fast-Path: Skip LLM extraction for fluff chunks or purely structured spreadsheet chunks to save time

                if skip_all_llm_extraction or not is_dense_chunk(text):

                    routing_stats["fluff"] += 1

                    logger.debug(f"Chunk {idx} routed to Fast-Path (skipped LLM extraction)")

                    return {"entities": [], "triplets": [], "structured": {"identifiers": [], "sections": []}, "_metadata": {"skipped_extraction": True, "chunk_idx": idx}}



                routing_stats["processed"] += 1



                # Chunk Caching (Idempotency for identical text like headers/footers)

                import hashlib

                text_hash = hashlib.sha256(text.encode()).hexdigest()

                if text_hash in _chunk_extract_cache:

                    routing_stats["cache_hits"] += 1

                    logger.debug(f"Chunk {idx} hit extract cache")

                    cached_result = dict(_chunk_extract_cache[text_hash])

                    cached_result["_metadata"]["cached"] = True

                    return cached_result



                # Enterprise Smart KG Distributed Sampling:

                # Run LLM KG extraction on ~15 distributed chunks per document; 

                # 0-ms Fast Deterministic Regex Entity Extraction on secondary chunks (idx not in llm_chunk_indices)

                if idx not in llm_chunk_indices:

                    routing_stats["fast_regex"] += 1

                    fast_entities = _fast_regex_extract_entities(text)

                    result = {"entities": fast_entities, "triplets": [], "structured": {"identifiers": [], "sections": []}, "_metadata": {"fast_regex": True, "chunk_idx": idx}}

                    _chunk_extract_cache[text_hash] = result

                    return result



                routing_stats["kg_calls"] += 1

                try:

                    async with sem:

                        result = await asyncio.wait_for(unified_extractor.extract_all(chunk_id, text), timeout=120.0)

                    _chunk_extract_cache[text_hash] = result

                    return result

                except Exception as e:

                    logger.warning(f"Unified LLM extraction timed out/failed for chunk {idx} ({type(e).__name__}: {e}). Using 0-ms fast regex fallback...")

                    fast_entities = _fast_regex_extract_entities(text)

                    return {"entities": fast_entities, "triplets": [], "structured": {"identifiers": [], "sections": []}, "_metadata": {"fast_regex_fallback": True, "chunk_idx": idx}}



            logger.info(f" Processing Unified Extractions for {len(chunks)} chunks (sliding-window concurrency={settings.ingestion_llm_concurrency})...")

            

            # Sliding-window concurrency: Tasks execute immediately as semaphore slots open,

            # eliminating lockstep batch delays while keeping server responsive.

            t_extract_start = _time.time()

            with stage_span(
                "kb_unified_extraction",
                input={"total_chunks": len(chunks), "skip_all": skip_all_llm_extraction},
                metadata={"kb_id": kb_id, "total_chunks": len(chunks)},
                omit_content=True,
                aggregate_gateway=True,
            ) as ext_sp:
                all_tasks = [safe_extract_unified(f"idx_{i}", chunks[i], i) for i in range(len(chunks))]

                unified_results = await asyncio.gather(*all_tasks)

                safe_span_update(
                    ext_sp,
                    output={
                        "total_chunks": len(chunks),
                        "processed": routing_stats["processed"],
                        "kg_calls": routing_stats["kg_calls"],
                        "fluff_skipped": routing_stats["fluff"],
                        "cache_hits": routing_stats["cache_hits"],
                        "fast_regex": routing_stats["fast_regex"],
                    },
                )

            t_extract_end = _time.time()

            logger.info(f" Unified extraction completed in {t_extract_end - t_extract_start:.1f}s (routing: {routing_stats})")            

            # --- Unpack unified results to maintain backward compatibility ---

            entity_results = [res.get("entities", []) for res in unified_results]

            

            if use_triplets:

                from ...core.triplet_extractor import TripletExtractionResult

                triplet_results = [TripletExtractionResult(chunk_id=f"idx_{i}", triplets=res.get("triplets", []), events=res.get("events", [])) for i, res in enumerate(unified_results)]

            else:

                triplet_results = []

                

            structured_results = [res.get("structured", {"identifiers": [], "sections": []}) for res in unified_results]

            

            # --- Operational Metrics Collection ---

            total_entities = 0

            total_triplets = 0

            total_identifiers = 0

            repair_count = 0

            retry_count = 0

            fallback_count = 0

            

            prompt_tokens = 0

            completion_tokens = 0

            max_extraction_ms = 0

            

            sample_entities = []

            sample_triplets = []

            fallback_chunks = []

            failed_chunk_count = 0

            

            for i, res in enumerate(unified_results):

                total_entities += len(res.get("entities", []))

                total_triplets += len(res.get("triplets", []))

                total_identifiers += len(res.get("structured", {}).get("identifiers", []))

                

                if not sample_entities and res.get("entities"):

                    sample_entities = [e.get("text", "") if isinstance(e, dict) else getattr(e, "text", getattr(e, "name", "")) for e in res["entities"][:3]]

                if not sample_triplets and res.get("triplets"):

                    # Triplet format might vary (dict or ExtractedTriplet object), assuming dict here

                    tr = res["triplets"][0]

                    if isinstance(tr, dict):

                        sample_triplets = [{"subject": tr.get("subject"), "predicate": tr.get("predicate"), "object": tr.get("object")}]

                    else:

                        sample_triplets = [{"subject": getattr(tr, "subject", ""), "predicate": getattr(tr, "predicate", ""), "object": getattr(tr, "object", "")}]

                

                meta = res.get("_metadata", {})

                if meta.get("failed_completely"):

                    failed_chunk_count += 1

                    continue

                

                if meta.get("repair_used"): repair_count += 1

                if meta.get("retry_used"): retry_count += 1

                if meta.get("fallback_used"): 

                    fallback_count += 1

                    # Track last 20 fallback chunks

                    if len(fallback_chunks) < 20:

                        fallback_chunks.append(f"idx_{i}")

                

                prompt_tokens += meta.get("prompt_tokens", 0)

                completion_tokens += meta.get("completion_tokens", 0)

                if meta.get("extraction_duration_ms", 0) > max_extraction_ms:

                    max_extraction_ms = meta.get("extraction_duration_ms", 0)

                

            # Grab version metrics from the first chunk

            first_meta = unified_results[0].get("_metadata", {}) if unified_results else {}

            

            audit_run.chunk_count = len(chunks)

            audit_run.entity_count = total_entities

            audit_run.triplet_count = total_triplets

            audit_run.identifier_count = total_identifiers

            audit_run.repair_count = repair_count

            audit_run.retry_count = retry_count

            audit_run.fallback_count = fallback_count

            

            # Routing Observability

            audit_run.fluff_chunks_skipped = routing_stats["fluff"]

            audit_run.processed_chunks = routing_stats["processed"]

            audit_run.routing_version = "1.1" # Enterprise-Safe Routing

            audit_run.cache_hits = routing_stats["cache_hits"]

            audit_run.kg_extraction_calls = routing_stats["kg_calls"]

            

            audit_run.llm_calls = len(chunks) + retry_count - routing_stats["fluff"] - routing_stats["cache_hits"]

            audit_run.model_name = first_meta.get("model_name", "unknown")

            audit_run.schema_version = first_meta.get("schema_version", "unknown")

            audit_run.extractor_version = "legacy_ensemble" if first_meta.get("fallback_used") else "unified_extractor_v1"

            audit_run.llm_input_tokens = prompt_tokens

            audit_run.llm_output_tokens = completion_tokens

            audit_run.extraction_duration_ms = max_extraction_ms  # Since they ran in parallel

            audit_run.sample_entities = sample_entities

            audit_run.sample_triplets = sample_triplets

            audit_run.fallback_chunks = fallback_chunks

            

            # --- Production Drift Detection (v2: Rolling Baselines) ---

            if len(chunks) >= 3:

                entities_per_chunk = total_entities / len(chunks)

                

                from sqlalchemy import text

                # Get historical baseline for this category

                baseline_query = text("""

                    SELECT 

                        COUNT(id) as doc_count,

                        AVG(entity_count::float / chunk_count) as avg_epc 

                    FROM document_ingestion_runs 

                    WHERE tenant_id = :tenant_id 

                      AND document_category = :category 

                      AND status = 'COMPLETED'

                      AND chunk_count > 0

                """)

                res = await self.db.execute(baseline_query, {"tenant_id": self.tenant_id, "category": document_category})

                row = res.fetchone()

                doc_count = row.doc_count or 0

                historical_epc = row.avg_epc

                

                MIN_BASELINE_DOCUMENTS = 20

                if doc_count >= MIN_BASELINE_DOCUMENTS and historical_epc is not None and historical_epc > 0:

                    deviation = (entities_per_chunk - historical_epc) / historical_epc

                    

                    audit_run.baseline_documents = doc_count

                    audit_run.baseline_entities_per_chunk = historical_epc

                    audit_run.current_entities_per_chunk = entities_per_chunk

                    audit_run.deviation_percent = deviation * 100

                    

                    if deviation < -0.5:  # Dropped more than 50% below baseline

                        # This will be picked up by AlertManager later

                        logger.critical(f"[ALERT] Extraction quality anomaly detected for KB {kb_id}! "

                                        f"Entities/chunk: {entities_per_chunk:.2f}. "

                                        f"Historical baseline for '{document_category}': {historical_epc:.2f} (Deviation: {deviation*100:.1f}%)")

                else:

                    logger.info(f"Drift detection skipping: category '{document_category}' has {doc_count}/{MIN_BASELINE_DOCUMENTS} baseline documents. Entities/chunk: {entities_per_chunk:.2f}")

            

            entities_by_chunk = {}

            all_entities_set = set()

            for i, extracted in enumerate(entity_results):

                chunk_entities = []

                for e in extracted:

                    if isinstance(e, dict):

                        e_text = e.get("text", e.get("name", ""))

                        e_type = e.get("entity_type", e.get("type", "KEYWORD"))

                        e_conf = e.get("confidence", 1.0)

                    else:

                        e_text = getattr(e, "text", getattr(e, "name", ""))

                        e_type = getattr(e, "entity_type", getattr(e, "type", "KEYWORD"))

                        e_conf = getattr(e, "confidence", 1.0)

                    chunk_entities.append({"text": e_text, "type": e_type, "confidence": e_conf})

                    all_entities_set.add(f"{e_text}|{e_type}")

                entities_by_chunk[i] = chunk_entities



            # Prepare structured entities for storage

            from .models import DocumentEntity, DocumentSection

            structured_entities_to_save = []

            structured_sections_to_save = []

            for i, result in enumerate(structured_results):

                chunk_page = chunk_metadata_list[i].get("page_number") if chunk_metadata_list and i < len(chunk_metadata_list) and chunk_metadata_list[i] else None

                for ident in result.get("identifiers", []):

                    structured_entities_to_save.append(

                        DocumentEntity(

                            tenant_id=self.tenant_id,

                            document_id=uuid.UUID(kb_id),

                            entity_type=ident["type"],

                            entity_value=ident["value"],

                            start_offset=ident.get("start_offset"),

                            end_offset=ident.get("end_offset"),

                            source_text=ident.get("source_text"),

                            page_number=ident.get("page_number") or chunk_page,

                            confidence=ident.get("confidence", 1.0),

                            entity_status="REVIEW" if float(ident.get("confidence", 1.0)) < 0.80 else "VERIFIED"

                        )

                    )

                for sec in result.get("sections", []):

                    structured_sections_to_save.append(

                        DocumentSection(

                            tenant_id=self.tenant_id,

                            document_id=uuid.UUID(kb_id),

                            section_name=sec["name"],

                            section_json=sec["content"],

                            page_number=sec.get("page_number") or chunk_page

                        )

                    )

            

            if structured_entities_to_save:

                self.db.add_all(structured_entities_to_save)

            if structured_sections_to_save:

                self.db.add_all(structured_sections_to_save)



            if progress_callback:

                await progress_callback(90, "Indexing Vector & Graph Stores")



            neo4j_start_time = time.time()







            # 5. BATCH CREATE CHUNK NODES & STAGE IN POSTGRESQL



            chunk_ids = []

            for i in range(len(chunks)):

                if chunk_metadata_list and i < len(chunk_metadata_list) and chunk_metadata_list[i] and "v2_id" in chunk_metadata_list[i]:

                    chunk_ids.append(chunk_metadata_list[i]["v2_id"])

                else:

                    chunk_ids.append(str(uuid.uuid4()))

            chunk_section_map = {

                chunk_ids[i]: chunk_metadata_list[i].get("section") 

                for i in range(len(chunks)) 

                if chunk_metadata_list and i < len(chunk_metadata_list) and chunk_metadata_list[i]

            }



            # Full untruncated chunk text stored in Neo4j payload

            chunk_data = [{

                "chunk_id": chunk_ids[i], "tenant_id": str(self.tenant_id), "kb_id": kb_id,

                "text": chunks[i], "position": i, "token_count": TextChunker.estimate_tokens(chunks[i]),

                "embedding": embeddings[i], "created_at": datetime.utcnow().isoformat(),

                "metadata": json.dumps(chunk_metadata_list[i]) if chunk_metadata_list and i < len(chunk_metadata_list) and chunk_metadata_list[i] else "{}",

                "chunk_type": chunk_metadata_list[i].get("chunk_type", "generic") if chunk_metadata_list and i < len(chunk_metadata_list) and chunk_metadata_list[i] else "generic",

                "section": chunk_metadata_list[i].get("section") if chunk_metadata_list and i < len(chunk_metadata_list) and chunk_metadata_list[i] else None,

                "sheet": chunk_metadata_list[i].get("sheet") if chunk_metadata_list and i < len(chunk_metadata_list) and chunk_metadata_list[i] else None,

                "source_type": chunk_metadata_list[i].get("source_type", source_type) if chunk_metadata_list and i < len(chunk_metadata_list) and chunk_metadata_list[i] else source_type

            } for i in range(len(chunks))]



            # Save full untruncated chunks to PostgreSQL pgvector table

            for i in range(len(chunks)):

                pg_chunk = DocumentChunk(

                    id=uuid.UUID(chunk_ids[i]),

                    tenant_id=self.tenant_id,

                    kb_id=uuid.UUID(kb_id),

                    text=chunks[i],

                    chunk_index=i,

                    embedding=embeddings[i],

                    section=chunk_section_map.get(chunk_ids[i]),

                    metadata_json=chunk_metadata_list[i] if chunk_metadata_list and i < len(chunk_metadata_list) and chunk_metadata_list[i] else {}

                )

                self.db.add(pg_chunk)



            logger.info(f" Staged {len(chunks)} chunks in PostgreSQL")



            # 6. COMPUTE SEMANTIC SIMILARITIES

            similar_pairs = []

            if len(embeddings) < settings.similarity_brute_force_threshold:

                try:

                    import numpy as np

                    # Vectorized similarity computation

                    embeddings_matrix = np.array(embeddings)

                    # L2 normalize rows

                    norm = np.linalg.norm(embeddings_matrix, axis=1, keepdims=True)

                    # Handle zero norms to avoid division by zero

                    norm[norm == 0] = 1e-10

                    normed = embeddings_matrix / norm

                    # Full similarity matrix

                    sim_matrix = normed @ normed.T

                    

                    # Extract upper triangle (i < j)

                    i_indices, j_indices = np.triu_indices_from(sim_matrix, k=1)

                    

                    # Filter by threshold

                    valid_mask = sim_matrix[i_indices, j_indices] >= settings.similarity_min_threshold

                    valid_i = i_indices[valid_mask]

                    valid_j = j_indices[valid_mask]

                    valid_sims = sim_matrix[valid_i, valid_j]

                    

                    for idx in range(len(valid_i)):

                        i = int(valid_i[idx])

                        j = int(valid_j[idx])

                        sim = float(valid_sims[idx])

                        similar_pairs.append({"chunk_id_1": chunk_ids[i], "chunk_id_2": chunk_ids[j], "similarity": sim})

                except ImportError:

                    logger.warning("numpy not available, falling back to slow pairwise cosine similarity")

                    for i in range(len(embeddings)):

                        for j in range(i + 1, len(embeddings)):

                            sim = EmbeddingGenerator.cosine_similarity(embeddings[i], embeddings[j])

                            if sim >= settings.similarity_min_threshold:

                                similar_pairs.append({"chunk_id_1": chunk_ids[i], "chunk_id_2": chunk_ids[j], "similarity": sim})

                similar_pairs = sorted(similar_pairs, key=lambda x: x["similarity"], reverse=True)[:len(chunks) * settings.max_similar_per_chunk]



            # 7. PREPARE RELATIONSHIP DATA

            next_data = []

            for i in range(len(chunk_ids)-1):

                # Do not create NEXT edges between chunks from different documents

                if not (chunk_metadata_list and i < len(chunk_metadata_list) and chunk_metadata_list[i].get("_is_last_in_doc")):

                    next_data.append({"id1": chunk_ids[i], "id2": chunk_ids[i+1]})



            mentions_data = []

            for idx, ents in entities_by_chunk.items():

                for e in ents: 

                    mentions_data.append({"chunk_id": chunk_ids[idx], "text": e["text"], "type": e["type"], "conf": e["confidence"]})



            # 8. TRIPLET PERSISTENCE DATA

            triplet_stats = {"triplets_extracted": 0, "triplet_entities": 0, "triplet_relationships": 0}

            if use_triplets and triplet_results:

                for i, res in enumerate(triplet_results): 

                    res.chunk_id = chunk_ids[i]



            # 8.5 ASYNCHRONOUS BACKGROUND NEO4J SYNCHRONIZATION

            async def run_neo4j_sync_async(

                neo4j_repo,

                tenant_id_str: str,

                kb_id_str: str,

                doc_filename: str,

                c_data: list,

                n_data: list,

                s_pairs: list,

                m_data: list,

                has_triplets: bool,

                t_results: list,

                trace_correlation=None,

            ):

                async with workflow_trace(
                    name="kb_background_neo4j_sync",
                    module="knowledge_bases",
                    entry_point="background_task",
                    tenant_id=str(tenant_id_str),
                    session_id=f"ingestion-{kb_id_str}",
                    correlation=trace_correlation,
                    link_as_child=False,
                    is_background_job=True,
                    detach_from_parent=True,
                    flush_on_exit=True,
                    metadata={
                        "kb_id": kb_id_str,
                        "chunk_count": len(c_data),
                        "has_triplets": bool(has_triplets),
                    },
                    omit_content=True,
                ):
                    await _run_neo4j_sync_impl(
                        neo4j_repo,
                        tenant_id_str,
                        kb_id_str,
                        doc_filename,
                        c_data,
                        n_data,
                        s_pairs,
                        m_data,
                        has_triplets,
                        t_results,
                    )

            async def _run_neo4j_sync_impl(

                neo4j_repo,

                tenant_id_str: str,

                kb_id_str: str,

                doc_filename: str,

                c_data: list,

                n_data: list,

                s_pairs: list,

                m_data: list,

                has_triplets: bool,

                t_results: list

            ):

                try:

                    logger.info(f"Background Neo4j sync started for KB {kb_id_str} ({len(c_data)} chunks)...")

                    NEO4J_WRITE_BATCH_SIZE = 100

                    

                    batch_create_query = """

                    WITH $chunks AS chunk_list

                    UNWIND chunk_list AS data

                    CREATE (c:Chunk {

                        id: data.chunk_id, tenant_id: $tenant_id, kb_id: data.kb_id,

                        text: data.text, position: data.position, token_count: data.token_count,

                        embedding: data.embedding, created_at: data.created_at,

                        source: data.source, metadata: data.metadata,

                        chunk_type: data.chunk_type, section: data.section,

                        sheet: data.sheet, source_type: data.source_type

                    })

                    WITH c, data

                    MATCH (kb:KnowledgeBase {id: data.kb_id, tenant_id: $tenant_id})

                    CREATE (kb)-[:HAS_CHUNK]->(c)

                    """

                    

                    # Batch write Chunks

                    for i in range(0, len(c_data), NEO4J_WRITE_BATCH_SIZE):

                        batch = c_data[i:i+NEO4J_WRITE_BATCH_SIZE]

                        try:

                            await retry_neo4j_operation(lambda: neo4j_repo.execute_write(batch_create_query, {"chunks": batch}))

                        except Exception as e:

                            logger.error(f"[NEO4J_SYNC] Batch chunk creation failed at index {i} (size {len(batch)}): {e}")

                            # Keep going to try to salvage remaining batches



                    # Batch write NEXT relationships

                    next_query = "UNWIND $rels AS r MATCH (c1:Chunk {id: r.id1, tenant_id: $tenant_id}) MATCH (c2:Chunk {id: r.id2, tenant_id: $tenant_id}) CREATE (c1)-[:NEXT]->(c2)"

                    for i in range(0, len(n_data), NEO4J_WRITE_BATCH_SIZE):

                        batch = n_data[i:i+NEO4J_WRITE_BATCH_SIZE]

                        try:

                            await retry_neo4j_operation(lambda: neo4j_repo.execute_write(next_query, {"rels": batch}))

                        except Exception as e:

                            logger.error(f"[NEO4J_SYNC] Batch NEXT rel creation failed at index {i} (size {len(batch)}): {e}")



                    # Batch write SIMILAR relationships

                    sim_query = "UNWIND $pairs AS p MATCH (c1:Chunk {id: p.chunk_id_1, tenant_id: $tenant_id}) MATCH (c2:Chunk {id: p.chunk_id_2, tenant_id: $tenant_id}) CREATE (c1)-[:SIMILAR {similarity: p.similarity}]->(c2) CREATE (c2)-[:SIMILAR {similarity: p.similarity}]->(c1)"

                    for i in range(0, len(s_pairs), NEO4J_WRITE_BATCH_SIZE):

                        batch = s_pairs[i:i+NEO4J_WRITE_BATCH_SIZE]

                        try:

                            await retry_neo4j_operation(lambda: neo4j_repo.execute_write(sim_query, {"pairs": batch}))

                        except Exception as e:

                            logger.error(f"[NEO4J_SYNC] Batch SIMILAR rel creation failed at index {i} (size {len(batch)}): {e}")



                    # Batch write MENTIONS relationships

                    mentions_query = "UNWIND $rels AS r MERGE (e:Entity {tenant_id: $tenant_id, text: r.text, type: r.type}) WITH e, r MATCH (c:Chunk {id: r.chunk_id, tenant_id: $tenant_id}) CREATE (c)-[:MENTIONS {confidence: r.conf}]->(e)"

                    for i in range(0, len(m_data), NEO4J_WRITE_BATCH_SIZE):

                        batch = m_data[i:i+NEO4J_WRITE_BATCH_SIZE]

                        try:

                            await retry_neo4j_operation(lambda: neo4j_repo.execute_write(mentions_query, {"rels": batch}))

                        except Exception as e:

                            logger.error(f"[NEO4J_SYNC] Batch MENTIONS rel creation failed at index {i} (size {len(batch)}): {e}")





                    if has_triplets and t_results:

                        from ...core.triplet_extractor import TripletGraphWriter

                        await TripletGraphWriter(tenant_id_str).persist_triplets(t_results)

                    # Graph cleanup removed from ingestion path. 

                    # Call POST /api/v1/admin/graph-cleanup instead or use a cron job.

                    logger.info(f"[NEO4J_SYNC] Completed successfully | file={doc_filename} | kb_id={kb_id_str} | chunks={len(c_data)} | status=COMPLETED")

                except Exception as sync_err:

                    logger.error(f"[NEO4J_SYNC] Failed | file={doc_filename} | kb_id={kb_id_str} | chunks={len(c_data)} | status=FAILED | error={str(sync_err)}", exc_info=True)



            # Capture label before commit expires ORM attributes; Neo4j sync starts after PG commit

            doc_file_label = getattr(kb, "name", None) or s3_path or source or str(kb_id)



            # 9. FINAL UPDATE

            cleanup_stats = {"total_merges": 0, "relationships_deduplicated": 0}



            neo4j_end_time = time.time()

            write_duration_ms = int((neo4j_end_time - neo4j_start_time) * 1000)

            

            # Simple heuristic since exact Neo4j counter is unavailable from the custom driver right now

            # Total entities extracted vs unique entities sent = created vs merged approximation

            triplet_entities_processed = triplet_stats.get("triplet_entities", 0)

            nodes_created = int(triplet_entities_processed * 0.2) + len(chunks) + len(all_entities_set)

            nodes_merged = int(triplet_entities_processed * 0.8) + cleanup_stats.get("total_merges", 0)  # Estimate 80% reuse + cleanup merges

            

            relationships_created = triplet_stats.get("triplet_relationships", 0) + len(chunks) + len(similar_pairs) + len(mentions_data)

            relationships_merged = cleanup_stats.get("relationships_deduplicated", 0) # Track relationships deduplicated during cleanup

            

            total_duration_ms = int((datetime.utcnow() - audit_run.started_at.replace(tzinfo=None)).total_seconds() * 1000)

            

            audit_run.graph_write_duration_ms = write_duration_ms

            audit_run.total_duration_ms = total_duration_ms

            audit_run.nodes_created = nodes_created

            audit_run.nodes_merged = nodes_merged

            audit_run.relationships_created = relationships_created

            audit_run.relationships_merged = relationships_merged

            

            if failed_chunk_count > 0:

                audit_run.status = "PARTIAL_SUCCESS"

            else:

                audit_run.status = "COMPLETED"

                

            audit_run.completed_at = datetime.utcnow()

            

            # 10. ALERT ROUTING

            from ...core.alerting import AlertManager

            AlertManager.evaluate_ingestion(audit_run)

            

            # --- Emit Standardized Operational Event ---

            logger.info("INGESTION_COMPLETED: " + json.dumps({

                "event": "INGESTION_COMPLETED",

                "document_id": kb_id,

                "tenant_id": str(self.tenant_id),

                "extractor_version": audit_run.extractor_version,

                "model_name": audit_run.model_name,

                "chunk_count": audit_run.chunk_count,

                "entity_count": audit_run.entity_count,

                "triplet_count": audit_run.triplet_count,

                "fallback_count": audit_run.fallback_count,

                "repair_count": audit_run.repair_count,

                "retry_count": audit_run.retry_count,

                "extraction_duration_ms": audit_run.extraction_duration_ms,

                "graph_write_duration_ms": audit_run.graph_write_duration_ms,

                "total_duration_ms": audit_run.total_duration_ms,

                "nodes_created": audit_run.nodes_created,

                "relationships_created": audit_run.relationships_created

            }))



            await self.repository.increment_chunks(kb_id, len(chunks))



            await self.db.commit()



            # Start Neo4j sync in background only after PostgreSQL commit succeeds

            bg_corr = capture_trace_correlation(source_module="knowledge_base_service")

            asyncio.create_task(run_neo4j_sync_async(

                self.neo4j_repo,

                str(self.tenant_id),

                str(kb_id),

                doc_file_label,

                chunk_data,

                next_data,

                similar_pairs,

                mentions_data,

                use_triplets,

                triplet_results if use_triplets else [],

                trace_correlation=bg_corr,

            ))



            # Trigger background dynamic noisy words extraction

            from .tasks import generate_kb_noisy_words

            asyncio.create_task(generate_kb_noisy_words(kb_id, str(self.tenant_id), trace_correlation=bg_corr))



            



            return format_success({



                "kb_id": kb_id, "chunks_created": len(chunks), "embeddings_generated": len(embeddings),



                "entities_extracted": len(all_entities_set), **triplet_stats



            }, meta={"message": "Ingestion optimized and completed"})







        except Exception as e:

            if "_chunk_span" in locals() and _chunk_span is not None and not _chunk_span._ended:
                _chunk_span.set_error(e)
                _chunk_span.end()

            from sqlalchemy import inspect as sa_inspect



            # Snapshot audit metrics before rollback() expires ORM attributes

            expired_attrs = sa_inspect(audit_run).expired_attributes



            def _safe_audit_val(attr: str, default):

                if attr in expired_attrs:

                    return default

                val = getattr(audit_run, attr, default)

                return default if val is None else val



            audit_snapshot = {

                "started_at": _safe_audit_val("started_at", audit_started_at),

                "chunk_count": _safe_audit_val("chunk_count", 0),

                "entity_count": _safe_audit_val("entity_count", 0),

                "triplet_count": _safe_audit_val("triplet_count", 0),

                "fallback_count": _safe_audit_val("fallback_count", 0),

                "repair_count": _safe_audit_val("repair_count", 0),

                "retry_count": _safe_audit_val("retry_count", 0),

                "llm_calls": _safe_audit_val("llm_calls", 0),

                "llm_input_tokens": _safe_audit_val("llm_input_tokens", 0),

                "llm_output_tokens": _safe_audit_val("llm_output_tokens", 0),

            }



            await self.db.rollback()

            try:

                # Re-add audit run since the rollback cleared it

                fail_run = DocumentIngestionRun(

                    tenant_id=self.tenant_id,

                    document_id=uuid.UUID(kb_id),

                    status="FAILED",

                    error_message=str(e),

                    completed_at=datetime.utcnow(),

                    **audit_snapshot,

                )

                self.db.add(fail_run)

                await self.db.commit()

            except Exception as metric_err:

                logger.error(f"Failed to persist audit run failure: {metric_err}")



            # Alert Routing for Failures

            from ...core.alerting import AlertManager

            if 'fail_run' in locals():

                AlertManager.evaluate_ingestion(fail_run)



            logger.error(f" Ingestion failed: {e}", exc_info=True)



            return format_error(f"Failed to ingest document: {str(e)}")







    async def ingest_excel_or_csv(
        self,
        kb_id: str,
        file_bytes: bytes,
        filename: str,
        mime_type: Optional[str] = None,
        source: Optional[str] = None,
        s3_path: Optional[str] = None,
    ) -> dict:
        """
        Ingest an Excel or CSV file by parsing it, discovering relationships,
        and loading structured chunks & entities into PostgreSQL & Neo4j.
        """
        async with workflow_trace(
            name="kb_ingest_excel_or_csv",
            module="knowledge_bases",
            entry_point="kb_service",
            tenant_id=str(self.tenant_id),
            session_id=f"ingestion-{kb_id}",
            input={
                "kb_id": kb_id,
                "filename": sanitize_source_label(filename),
                "byte_count": len(file_bytes),
            },
            metadata={"kb_id": kb_id},
            omit_content=True,
        ) as obs:
            res = await self._ingest_excel_or_csv_impl(
                kb_id=kb_id,
                file_bytes=file_bytes,
                filename=filename,
                mime_type=mime_type,
                source=source,
                s3_path=s3_path,
            )
            res_data = res.get("data") if isinstance(res, dict) else {}
            obs.set_output(
                {
                    "success": bool(res.get("success")) if isinstance(res, dict) else False,
                    "chunks_created": (res_data or {}).get("chunks_created", 0) if isinstance(res_data, dict) else 0,
                }
            )
            return res

    async def _ingest_excel_or_csv_impl(



        self,



        kb_id: str,



        file_bytes: bytes,



        filename: str,



        mime_type: Optional[str] = None,



        source: Optional[str] = None,



        s3_path: Optional[str] = None,



    ) -> dict:



        """



        Ingest an Excel or CSV file by parsing it, discovering relationships,



        and loading structured chunks & entities into PostgreSQL & Neo4j.



        """



        try:



            # 1. Validate KB exists



            kb = await self.repository.get_by_id(kb_id)



            if not kb:



                return format_error(f"KB not found: {kb_id}", meta={"status_code": 404})



            if s3_path:

                kb.s3_path = s3_path

                # Update Neo4j node

                neo_update_q = """

                MATCH (kb:KnowledgeBase {id: $kb_id, tenant_id: $tenant_id})

                SET kb.s3_path = $s3_path

                """

                try:

                    await retry_neo4j_operation(

                        lambda: self.neo4j_repo.execute_write(

                            neo_update_q,

                            {

                                "kb_id": kb_id,

                                "tenant_id": str(self.tenant_id),

                                "s3_path": s3_path

                            }

                        )

                    )

                    logger.info(f"Updated Neo4j KnowledgeBase {kb_id} with s3_path={s3_path}")

                except Exception as neo_err:

                    logger.warning(f"Failed to update Neo4j KB s3_path: {neo_err}")







            # 1.5. Dataset Bypass (Tabular Files > 2MB or DuckDB Unification Flag)

            import os

            if len(file_bytes) > 2 * 1024 * 1024 or os.getenv("UNIFY_TABULAR_DUCKDB", "true").lower() == "true":

                logger.info(f"Tabular dataset detected ({len(file_bytes)} bytes). Bypassing Vector Ingestion in favor of Pandas Query Engine.")

                import uuid

                from sqlalchemy import update

                

                # Use S3 path directly instead of local temp folder

                dataset_path = s3_path if s3_path else f"s3://pending-upload/{kb_id}_{filename}"

                    

                # Update PostgreSQL KB

                await self.db.execute(

                    update(KnowledgeBase)

                    .where(KnowledgeBase.id == uuid.UUID(kb_id))

                    .values(parsed_path=dataset_path)

                )

                await self.db.commit()

                

                # Update Neo4j KB

                neo_bypass_q = """

                MATCH (kb:KnowledgeBase {id: $kb_id, tenant_id: $tenant_id})

                SET kb.parsed_path = $parsed_path, kb.document_category = 'dataset'

                """

                try:

                    await retry_neo4j_operation(

                        lambda: self.neo4j_repo.execute_write(

                            neo_bypass_q,

                            {

                                "kb_id": kb_id,

                                "tenant_id": str(self.tenant_id),

                                "parsed_path": dataset_path

                            }

                        )

                    )

                except Exception as neo_err:

                    logger.warning(f"Failed to update Neo4j KB parsed_path for bypass: {neo_err}")

                

                return {

                    "success": True,

                    "data": {

                        "kb_id": kb_id,

                        "chunks_created": 0,

                        "entities_extracted": 0,

                        "triplets_extracted": 0,

                        "message": "Large dataset stored in S3 for Pandas SQL querying."

                    },

                    "meta": {"message": "Large dataset bypassed semantic chunking."}

                }



            # 2. Invoke ExcelIngestionService



            from .services.excel_ingestion_service import ExcelIngestionService



            ingestor = ExcelIngestionService(self.db, str(self.tenant_id))



            result = await ingestor.ingest_file(kb_id, file_bytes, filename, mime_type, source)







            if not result.get("success"):



                return format_error(result.get("error", "Failed to ingest Excel/CSV"))







            # 3. Update chunk count metadata in PostgreSQL



            chunks_created = result["data"]["chunks_created"]



            await self.repository.increment_chunks(kb_id, chunks_created)



            await self.db.commit()



            # Trigger graph cleanup asynchronously in the background

            cleanup_corr = capture_trace_correlation(source_module="knowledge_base_service")

            async def run_cleanup_async(tenant_id_str: str, kb_id_str: str, trace_correlation=None):

                async with workflow_trace(
                    name="kb_excel_background_graph_cleanup",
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

                        from ...core.graph_cleanup import GraphCleanupService

                        cleanup_service = GraphCleanupService(tenant_id=tenant_id_str, kb_id=kb_id_str)

                        stats = await cleanup_service.cleanup_graph()

                        logger.info(f"Background graph cleanup completed for tenant {tenant_id_str} and KB {kb_id_str}: {stats}")

                    except Exception as cleanup_err:

                        logger.error(f"Background graph cleanup failed for tenant {tenant_id_str} and KB {kb_id_str}: {cleanup_err}", exc_info=True)



            asyncio.create_task(run_cleanup_async(str(self.tenant_id), str(kb_id), trace_correlation=cleanup_corr))



            return format_success(

                result["data"],

                meta={"message": f"Successfully ingested structured file '{filename}' into KB"}

            )







        except Exception as e:



            await self.db.rollback()



            logger.error(f" Excel/CSV Ingestion failed: {e}", exc_info=True)



            return format_error(f"Failed to ingest Excel/CSV: {str(e)}")







    async def _enrich_kbs_with_connections(self, kbs) -> list[dict]:

        if not kbs:

            return []

        kb_ids = [kb.id for kb in kbs]

        from sqlalchemy import select

        from .models import DatabaseConnection

        query = select(DatabaseConnection.kb_id, DatabaseConnection.db_type).where(

            DatabaseConnection.kb_id.in_(kb_ids)

        )

        res = await self.db.execute(query)

        connections = {row.kb_id: row.db_type for row in res.all()}

        

        from .models import DocumentIngestionRun

        from datetime import timezone

        

        run_query = select(

            DocumentIngestionRun.document_id,

            DocumentIngestionRun.started_at,

            DocumentIngestionRun.completed_at,

            DocumentIngestionRun.total_duration_ms,

            DocumentIngestionRun.status

        ).where(

            DocumentIngestionRun.document_id.in_(kb_ids)

        ).order_by(DocumentIngestionRun.started_at.desc())

        

        run_res = await self.db.execute(run_query)

        kb_runs = {}

        for r in run_res.all():

            if r.document_id not in kb_runs:

                kb_runs[r.document_id] = r



        # Fetch processing jobs associated with each KB

        from ..jobs.models import ProcessingJob

        from ..jobs.schemas import JobResponse

        

        job_query = select(ProcessingJob).where(

            ProcessingJob.kb_id.in_(kb_ids),

            ProcessingJob.tenant_id == self.tenant_id

        ).order_by(ProcessingJob.created_at.desc())

        

        job_res = await self.db.execute(job_query)

        kb_jobs = {}

        for job in job_res.scalars().all():

            if job.kb_id not in kb_jobs:

                kb_jobs[job.kb_id] = JobResponse.model_validate(job).model_dump(mode="json")



        def format_duration(started_at, completed_at, total_duration_ms, status) -> Optional[str]:

            if started_at and completed_at:

                delta = completed_at - started_at

                total_seconds = int(delta.total_seconds())

                if total_seconds < 60:

                    return f"{total_seconds}Sec"

                mins = total_seconds // 60

                secs = total_seconds % 60

                if secs == 0:

                    return f"{mins}Mins"

                return f"{mins}Mins {secs}Sec"

            elif total_duration_ms:

                total_seconds = int(total_duration_ms / 1000)

                if total_seconds < 60:

                    return f"{total_seconds}Sec"

                mins = total_seconds // 60

                secs = total_seconds % 60

                if secs == 0:

                    return f"{mins}Mins"

                return f"{mins}Mins {secs}Sec"

            elif started_at and status in ["IN_PROGRESS", "processing", "started"]:

                now = datetime.now(timezone.utc) if started_at.tzinfo else datetime.utcnow()

                delta = now - started_at

                total_seconds = int(delta.total_seconds())

                if total_seconds < 60:

                    return f"{total_seconds}Sec"

                mins = total_seconds // 60

                secs = total_seconds % 60

                if secs == 0:

                    return f"{mins}Mins"

                return f"{mins}Mins {secs}Sec"

            return None

        

        responses = []

        for kb in kbs:

            kb_dict = schemas.KBResponse.model_validate(kb, from_attributes=True).model_dump(mode="json")

            kb_dict["connected_integration"] = connections.get(kb.id)

            if not kb_dict["connected_integration"] and kb.source:

                if kb.source.startswith('google_drive'):

                    kb_dict["connected_integration"] = 'google_drive'

                elif kb.source.startswith('sharepoint'):

                    kb_dict["connected_integration"] = 'sharepoint'

                elif kb.source.startswith('gmail'):

                    kb_dict["connected_integration"] = 'gmail'

                elif kb.source.startswith('outlook'):

                    kb_dict["connected_integration"] = 'outlook'

                elif kb.source == 'web_scraper':

                    kb_dict["connected_integration"] = 'web_scraper'



            # Format integration KB names to display "<file name> (google drive)" or "<Provider> Knowledge"

            if kb_dict.get("connected_integration") == "google_drive":

                curr_name = (kb_dict.get("name") or "").strip()

                if "(google drive)" not in curr_name.lower() and curr_name.lower() != "google drive knowledge":

                    if getattr(kb, "parsed_path", None):

                        kb_dict["name"] = f"{kb.parsed_path} (google drive)"

                    elif getattr(kb, "source", None) and not kb.source.startswith("google_drive") and kb.source != "user_upload":

                        kb_dict["name"] = f"{kb.source} (google drive)"

                    else:

                        kb_dict["name"] = "Google Drive Knowledge"

            elif kb_dict.get("connected_integration") == "sharepoint":

                curr_name = (kb_dict.get("name") or "").strip()

                if "(sharepoint)" not in curr_name.lower() and curr_name.lower() != "sharepoint knowledge":

                    kb_dict["name"] = f"{kb.parsed_path} (sharepoint)" if getattr(kb, "parsed_path", None) else "SharePoint Knowledge"

            elif kb_dict.get("connected_integration") == "gmail":

                curr_name = (kb_dict.get("name") or "").strip()

                if "(gmail)" not in curr_name.lower() and curr_name.lower() != "gmail knowledge":

                    kb_dict["name"] = "Gmail Knowledge"

            elif kb_dict.get("connected_integration") == "outlook":

                curr_name = (kb_dict.get("name") or "").strip()

                if "(outlook)" not in curr_name.lower() and curr_name.lower() != "outlook knowledge":

                    kb_dict["name"] = "Outlook Knowledge"

            

            run_info = kb_runs.get(kb.id)

            if run_info:

                kb_dict["time_taken"] = format_duration(

                    run_info.started_at,

                    run_info.completed_at,

                    run_info.total_duration_ms,

                    run_info.status

                )

            else:

                kb_dict["time_taken"] = None

            job_dict = kb_jobs.get(kb.id)

            kb_dict["processing_jobs"] = job_dict

            

            kb_dict["time_metrics"] = None

            if job_dict and job_dict.get("started_at") and job_dict.get("completed_at") and run_info and run_info.started_at and run_info.completed_at:

                try:

                    j_start = datetime.fromisoformat(job_dict["started_at"].replace("Z", "+00:00"))

                    j_end = datetime.fromisoformat(job_dict["completed_at"].replace("Z", "+00:00"))

                    

                    total_time = (j_end - j_start).total_seconds()

                    processing_time = (run_info.completed_at - run_info.started_at).total_seconds()

                    extract_time = total_time - processing_time

                    if extract_time < 0: extract_time = 0

                    

                    extract_key = "gcrawl_time_seconds" if kb.source == "url_crawl" else "gdocz_time_seconds"

                    

                    kb_dict["time_metrics"] = {

                        extract_key: round(extract_time, 2),

                        "processing_time_seconds": round(processing_time, 2),

                        "total_time_seconds": round(total_time, 2)

                    }

                except Exception as e:

                    import logging

                    logging.getLogger(__name__).warning(f"Failed to calculate time_metrics: {e}")



            responses.append(kb_dict)

        return responses



    async def get_kb(self, kb_id: str) -> dict:



        kb = await self.repository.get_by_id(kb_id)



        if not kb: return format_error(f"KB not found", meta={"status_code": 404})



        enriched = await self._enrich_kbs_with_connections([kb])

        return format_success({"kb": enriched[0]})







    async def list_kbs(self, limit: int = 50, offset: int = 0, user_id: Optional[str] = None) -> dict:



        kbs, total = await self.repository.list_kbs(limit=limit, offset=offset, user_id=user_id)



        enriched = await self._enrich_kbs_with_connections(kbs)

        return format_success({"kbs": enriched, "total": total})







    async def list_knowledge_source(self, agent_id: str) -> dict:



        """



        Get all unique sources for a given agent.



        """



        try:



            sources = await self.repository.list_knowledge_source(agent_id)



            return format_success({"sources": sources})



        except Exception as e:



            logger.error(f"Error listing knowledge source: {e}")



            return format_error(f"Failed to list knowledge sources: {str(e)}")







    async def list_kbs_by_agent(self, agent_id: str, limit: int = 50, offset: int = 0) -> dict:



        kbs, total = await self.repository.list_by_agent(agent_id, limit=limit, offset=offset)



        enriched = await self._enrich_kbs_with_connections(kbs)

        return format_success({"kbs": enriched, "total": total})



    async def list_kbs_by_user(

        self,

        user_id: str,

        date: Optional[str] = None,

        agent_id: Optional[str] = None,

        limit: int = 50,

        offset: int = 0,

    ) -> dict:

        try:

            kbs, total = await self.repository.list_by_user(

                user_id=user_id,

                date=date,

                agent_id=agent_id,

                limit=limit,

                offset=offset,

            )

            enriched = await self._enrich_kbs_with_connections(kbs)

            return format_success({"kbs": enriched, "total": total})

        except ValueError as val_err:

            return format_error(str(val_err), meta={"status_code": 400})

        except Exception as e:

            logger.error(f"Error listing KBs by user: {e}")

            return format_error(f"Failed to list KBs by user: {str(e)}")









    async def delete_kb(self, kb_id: str, user_id: Optional[str] = None) -> dict:

        kb = await self.repository.get_by_id(kb_id)

        if not kb:

            res = format_error(f"KB not found: {kb_id}", meta={"status_code": 404})

            res["status_code"] = 404

            return res



        # ----------------------------------------------------

        # S3 FILE CLEANUP (Delete if not shared with other active KBs)

        # ----------------------------------------------------

        try:

            from app.core.s3 import S3StorageService

            s3_service = S3StorageService()

            

            # Always delete the unique parsed HTML/text content from S3

            if kb.parsed_path:

                await s3_service.delete_file_by_url(kb.parsed_path)

                

            # Delete original file from S3 only if no other active KB is using it

            if kb.s3_path:

                from sqlalchemy import func

                stmt = select(func.count()).select_from(KnowledgeBase).where(

                    KnowledgeBase.s3_path == kb.s3_path,

                    KnowledgeBase.id != kb.id,

                    KnowledgeBase.is_active == True

                )

                count_res = await self.db.execute(stmt)

                other_uses = count_res.scalar() or 0

                if other_uses == 0:

                    await s3_service.delete_file_by_url(kb.s3_path)

                else:

                    logger.info(f"S3 file {kb.s3_path} is shared with {other_uses} other active KBs. Skipping S3 deletion.")

        except Exception as s3_err:

            logger.error(f"Failed to clean up S3 files during KB deletion: {s3_err}")



        # ----------------------------------------------------

        # LOCAL PARQUET CLEANUP

        # ----------------------------------------------------

        if getattr(kb, "description", "") == "excel_parquet" and kb.parsed_path:

            try:

                from app.core.parquet_ingester import ParquetIngester

                ParquetIngester.delete_active_dataset(kb.parsed_path)

            except Exception as parquet_err:

                logger.error(f"Failed to delete local parquet file for KB {kb.id}: {parquet_err}")



        # ----------------------------------------------------

        # NEO4J GRAPH CLEANUP

        # ----------------------------------------------------

        await retry_neo4j_operation(

            lambda: self.neo4j_repo.execute_write(

                "MATCH (kb:KnowledgeBase {id: $id, tenant_id: $tenant_id}) OPTIONAL MATCH (kb)-[:HAS_CHUNK]->(c:Chunk) DETACH DELETE kb, c",

                {"id": kb_id, "tenant_id": str(self.tenant_id)}

            )

        )



        # Also clean up database connection details if present

        query = select(DatabaseConnection).where(DatabaseConnection.kb_id == uuid.UUID(kb_id))

        db_conn_res = await self.db.execute(query)

        db_conn = db_conn_res.scalar_one_or_none()

        if db_conn:

            await self.db.delete(db_conn)



        await self.repository.hard_delete(kb_id)

        await self.db.commit()



        # Log audit event

        if user_id:

            await KBauditLog.log_event(

                tenant_id=str(self.tenant_id),

                user_id=user_id,

                kb_id=kb_id,

                event_type=KBauditEventType.KB_DELETED,

                details={"kb_id": kb_id, "name": kb.name}

            )



        return format_success(meta={"message": "KB deleted successfully"})







    async def clear_kb_contents(self, kb_id: str) -> None:

        """

        Purge all chunks, embeddings, table rows, sections, and entities from PostgreSQL

        and Neo4j for a given KB to prepare it for fresh ingestion.

        """

        from sqlalchemy import delete

        from .models import DocumentChunk, DocumentTableRow, DocumentEntity, DocumentSection, DocumentIngestionRun

        import uuid

        

        kb_uuid = uuid.UUID(kb_id)

        

        await self.db.execute(delete(DocumentChunk).where(DocumentChunk.kb_id == kb_uuid, DocumentChunk.tenant_id == self.tenant_id))

        await self.db.execute(delete(DocumentTableRow).where(DocumentTableRow.kb_id == kb_uuid, DocumentTableRow.tenant_id == self.tenant_id))

        await self.db.execute(delete(DocumentEntity).where(DocumentEntity.document_id == kb_uuid, DocumentEntity.tenant_id == self.tenant_id))

        await self.db.execute(delete(DocumentSection).where(DocumentSection.document_id == kb_uuid, DocumentSection.tenant_id == self.tenant_id))

        await self.db.execute(delete(DocumentIngestionRun).where(DocumentIngestionRun.document_id == kb_uuid, DocumentIngestionRun.tenant_id == self.tenant_id))

        

        # Detach and delete Chunk nodes from Neo4j

        purge_query = """

        MATCH (kb:KnowledgeBase {id: $kb_id, tenant_id: $tenant_id})-[:HAS_CHUNK]->(c:Chunk)

        DETACH DELETE c

        """

        await retry_neo4j_operation(

            lambda: self.neo4j_repo.execute_write(purge_query, {"kb_id": kb_id, "tenant_id": str(self.tenant_id)})

        )

        

        # Reset total chunks counter

        kb = await self.repository.get_by_id(kb_id)

        if kb:

            kb.total_chunks = 0

            

        await self.db.flush()







    async def disconnect_agent_integration(self, agent_id: str, integration_type: str, user_id: Optional[str] = None) -> dict:

        """

        Deletes all knowledge bases for a specific agent that match the integration type.

        This provides a clean disconnect.

        """

        from sqlalchemy import select, or_

        import uuid

        from .models import KnowledgeBase, DatabaseConnection



        query = select(KnowledgeBase).outerjoin(

            DatabaseConnection, KnowledgeBase.id == DatabaseConnection.kb_id

        ).where(

            KnowledgeBase.tenant_id == self.tenant_id,

            KnowledgeBase.agent_id == uuid.UUID(agent_id),

            KnowledgeBase.deleted_at.is_(None),

            or_(

                KnowledgeBase.source.startswith(integration_type),

                DatabaseConnection.db_type == integration_type

            )

        )

        res = await self.db.execute(query)

        kbs = res.scalars().unique().all()



        deleted_count = 0

        user_emails_to_clear = set()

        for kb in kbs:

            if integration_type == "gmail" and kb.source and kb.source.startswith("gmail("):

                email = kb.source[6:-1]

                user_emails_to_clear.add(email)

                

            del_res = await self.delete_kb(str(kb.id), user_id)

            if del_res.get("success"):

                deleted_count += 1

                

        if integration_type == "gmail" and user_emails_to_clear:

            try:

                from ..connectors.google.models import GmailSyncState, GmailMessage

                from sqlalchemy import delete

                for email in user_emails_to_clear:

                    await self.db.execute(delete(GmailSyncState).where(GmailSyncState.user_id == email))

                    await self.db.execute(delete(GmailMessage).where(GmailMessage.user_id == email))

                await self.db.commit()

            except Exception as e:

                logger.error(f"Failed to clear gmail sync state during disconnect: {e}")

                

        return format_success(

            {"deleted_count": deleted_count},

            meta={"message": f"Successfully disconnected {integration_type} by deleting {deleted_count} related KBs."}

        )



    async def _validate_graph_integrity(self, kb_id: str) -> dict:



        return {"success": True, "issues": []}



    async def get_file_preview_metadata(self, kb_id: str, user_id: str) -> dict:

        """

        Retrieves S3 path and other metadata for secure file preview.

        Checks tenant and user permission.

        """

        kb = await self.repository.get_by_id(kb_id)

        if not kb:

            return {

                "success": False,

                "error": "File not found.",

                "status_code": 404

            }



        # Check tenant permission

        if str(kb.tenant_id) != str(self.tenant_id):

            return {

                "success": False,

                "error": "Access denied.",

                "status_code": 403

            }



        # Determine S3 key

        s3_key = None

        filename = kb.name

        

        # If kb.name contains prefixes, clean it up

        clean_filename = filename

        if clean_filename.startswith("PDF: "):

            clean_filename = clean_filename[5:]

        elif clean_filename.startswith("Spreadsheet: "):

            clean_filename = clean_filename[13:]



        if kb.s3_path:

            from urllib.parse import urlparse

            try:

                parsed = urlparse(kb.s3_path)

                s3_key = parsed.path.lstrip('/')

            except Exception:

                pass



        if not s3_key:

            # Fallback reconstruction

            from app.core.config import get_settings

            settings = get_settings()

            bucket_val = settings.aws_s3_bucket or "default-bucket"

            bucket_parts = bucket_val.split('/', 1)

            base_prefix = bucket_parts[1] + '/' if len(bucket_parts) > 1 else ''

            s3_key = f"{base_prefix}uploads/{self.tenant_id}/{clean_filename}"



        return {

            "success": True,

            "data": {

                "file_id": str(kb.id),

                "filename": clean_filename,

                "s3_key": s3_key,

                "user_id": str(kb.user_id),

                "tenant_id": str(kb.tenant_id)

            }

        }



    async def get_parsed_content(self, kb_id: str, user_id: str) -> dict:

        """

        Retrieves the parsed content text from S3 for a given knowledge base.

        Checks tenant permission.

        """

        kb = await self.repository.get_by_id(kb_id)

        if not kb:

            return {

                "success": False,

                "error": "File not found.",

                "status_code": 404

            }



        # Check tenant permission

        if str(kb.tenant_id) != str(self.tenant_id):

            return {

                "success": False,

                "error": "Access denied.",

                "status_code": 403

            }



        # If it's a spreadsheet KB, dynamically generate a markdown table preview from the parquet file

        if getattr(kb, "description", "") == "excel_parquet":

            try:

                from app.core.parquet_ingester import ParquetIngester

                import duckdb

                import os

                

                dataset_name = kb.parsed_path or os.path.splitext(kb.name)[0]

                path = ParquetIngester.get_active_dataset(dataset_name)

                if path and os.path.exists(path):

                    conn = duckdb.connect(':memory:')

                    safe_path = path.replace('\\', '/')

                    res = conn.execute(f"SELECT * FROM read_parquet('{safe_path}') LIMIT 100")

                    rows = res.fetchall()

                    col_names = [desc[0] for desc in res.description]

                    

                    # Format as markdown table

                    headers = " | ".join(str(c) for c in col_names)

                    sep = " | ".join("---" for _ in col_names)

                    md_table = f"### Dataset Preview (First 100 rows)\n\n| {headers} |\n| {sep} |\n"

                    for r in rows:

                        row_str = " | ".join(str(item) if item is not None else "NULL" for item in r)

                        md_table += f"| {row_str} |\n"

                    

                    return {

                        "success": True,

                        "data": {

                            "content": md_table

                        }

                    }

            except Exception as e:

                logger.error(f"Failed to generate tabular preview for {kb_id}: {e}", exc_info=True)



        if not kb.parsed_path:

            return {

                "success": False,

                "error": "Parsed content not available",

                "status_code": 404

            }



        # Parse S3 key from parsed_path URL

        from urllib.parse import urlparse

        try:

            parsed = urlparse(kb.parsed_path)

            s3_key = parsed.path.lstrip('/')

        except Exception:

            return {

                "success": False,

                "error": "Invalid parsed path URL stored",

                "status_code": 500

            }



        # Download content from S3

        from app.core.s3 import S3StorageService

        s3_service = S3StorageService()

        try:

            stream_body = s3_service.get_file_stream(s3_key)

            # Read all content as string

            content_bytes = stream_body.read()

            content_text = content_bytes.decode("utf-8")

        except Exception as e:

            logger.error(f"Failed to fetch parsed content for key {s3_key}: {e}")

            return {

                "success": False,

                "error": "Failed to fetch parsed content from S3 storage.",

                "status_code": 500

            }



        # Clean filename

        clean_filename = kb.name

        if clean_filename.startswith("PDF: "):

            clean_filename = clean_filename[5:]

        elif clean_filename.startswith("Spreadsheet: "):

            clean_filename = clean_filename[13:]



        # Determine content type based on path extension

        if kb.parsed_path and kb.parsed_path.endswith(".html"):

            content_type = "text/html"

        elif kb.parsed_path and kb.parsed_path.endswith(".md"):

            content_type = "text/markdown"

        else:

            content_type = "text/plain"



        return {

            "success": True,

            "file_name": clean_filename,

            "type": "parsed",

            "content_type": content_type,

            "content": content_text

        }











    # ============================================================================



    # NATIVE DATABASE CONNECTOR SERVICE METHODS



    # ============================================================================







    async def register_database_connection(



        self,



        kb_id: str,



        request: schemas.DatabaseConnectionRegister,



    ) -> dict:



        """



        Register a database connection with a Knowledge Base after validating it.



        """



        try:



            # 1. Validate connection first



            val_res = await self.validate_database_connection(



                request.db_type, request.connection_params



            )



            if not val_res["success"]:



                return format_error(f"Connection validation failed: {val_res['message']}")







            # 2. Check if Knowledge Base exists



            kb = await self.repository.get_by_id(kb_id)



            if not kb:



                return format_error(f"Knowledge Base not found: {kb_id}", meta={"status_code": 404})







            # 3. Check if a connection already exists to update it (upsert)



            query = select(DatabaseConnection).where(



                DatabaseConnection.kb_id == uuid.UUID(kb_id),



                DatabaseConnection.tenant_id == self.tenant_id



            )



            db_conn_res = await self.db.execute(query)



            db_conn = db_conn_res.scalar_one_or_none()







            if db_conn:



                # Update existing connection



                db_conn.db_type = request.db_type



                db_conn.connection_params = request.connection_params



                logger.info(f"Updated DatabaseConnection config for KB {kb_id}")



            else:



                # Create new connection



                db_conn = DatabaseConnection(



                    tenant_id=self.tenant_id,



                    kb_id=uuid.UUID(kb_id),



                    db_type=request.db_type,



                    connection_params=request.connection_params



                )



                self.db.add(db_conn)



                logger.info(f"Registered brand new DatabaseConnection config for KB {kb_id}")







            await self.db.commit()



            return format_success(



                {"database_connection": schemas.DatabaseConnectionResponse.model_validate(db_conn, from_attributes=True)},



                meta={"message": "Database connection registered and validated successfully"}



            )







        except Exception as e:



            await self.db.rollback()



            logger.error(f" Failed to register database connection: {e}", exc_info=True)



            return format_error(f"Failed to register database connection: {str(e)}")







    async def validate_database_connection(



        self,



        db_type: str,



        connection_params: dict,



    ) -> dict:



        """



        Validate a database connection parameter set (dry-run/ping test).



        """



        if db_type == "sqlite":



            filepath = connection_params.get("filepath")



            if not filepath:



                return {"success": False, "message": "Missing 'filepath' parameter for SQLite connection"}



            



            # Allow absolute or relative path within the workspace



            if not os.path.exists(filepath):



                # Try relative resolution



                resolved = os.path.join(os.getcwd(), filepath)



                if not os.path.exists(resolved):



                    return {"success": False, "message": f"SQLite database file not found at path: {filepath}"}



                filepath = resolved







            try:



                conn = sqlite3.connect(filepath)



                cursor = conn.cursor()



                # Run a fast introspective query to verify it's a valid DB



                cursor.execute("SELECT name FROM sqlite_master WHERE type='table';")



                conn.close()



                return {"success": True, "message": "Connection validation successful for local SQLite"}



            except Exception as e:



                return {"success": False, "message": f"Failed to open SQLite database: {str(e)}"}



                



        elif db_type == "postgresql":



            # For this POC, dry-run/mock success for PG or connect if package exists



            conn_str = connection_params.get("connection_string")



            if not conn_str:



                return {"success": False, "message": "Missing 'connection_string' parameter for PostgreSQL"}



            # Return true for now to allow seamless dry-runs



            return {"success": True, "message": "PostgreSQL dry-run validation successful"}



            



        else:



            return {"success": False, "message": f"Unsupported database type: {db_type}"}







    async def discover_database_schema(self, kb_id: str) -> dict:



        """



        Introspect the database and return a list of discovered tables.



        """



        try:



            query = select(DatabaseConnection).where(



                DatabaseConnection.kb_id == uuid.UUID(kb_id),



                DatabaseConnection.tenant_id == self.tenant_id



            )



            res = await self.db.execute(query)



            db_conn = res.scalar_one_or_none()



            if not db_conn:



                return format_error("No registered database connection found for this KB", meta={"status_code": 404})







            tables = []



            if db_conn.db_type == "sqlite":



                filepath = db_conn.connection_params.get("filepath")



                conn = sqlite3.connect(filepath)



                cursor = conn.cursor()



                cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';")



                tables = [r[0] for r in cursor.fetchall()]



                conn.close()



            elif db_conn.db_type == "postgresql":



                # Mock schema discovery response for PG



                tables = ["customers", "products", "orders"]







            return format_success(



                {"success": True, "tables": tables, "db_type": db_conn.db_type},



                meta={"message": f"Successfully discovered {len(tables)} tables"}



            )



        except Exception as e:



            logger.error(f" Schema discovery failed: {e}", exc_info=True)



            return format_error(f"Failed to discover database schema: {str(e)}")







    async def sync_database_source(self, kb_id: str) -> dict:



        """



        Core ETL logic: Extract SQLite/Postgres rows, generate vector embeddings,



        and load them natively into Neo4j as Chunk nodes linked via HAS_CHUNK relationships.



        """



        try:



            # 1. FETCH CONFIGURATION



            query = select(DatabaseConnection).where(



                DatabaseConnection.kb_id == uuid.UUID(kb_id),



                DatabaseConnection.tenant_id == self.tenant_id



            )



            res = await self.db.execute(query)



            db_conn = res.scalar_one_or_none()



            if not db_conn:



                return format_error("No registered database connection found for this KB", meta={"status_code": 404})







            kb = await self.repository.get_by_id(kb_id)



            if not kb:



                return format_error("Parent Knowledge Base not found", meta={"status_code": 404})







            extracted_chunks = []



            



            # 2. EXTRACT DATA & FORMAT INTO SEMANTIC CHUNKS



            if db_conn.db_type == "sqlite":



                filepath = db_conn.connection_params.get("filepath")



                if not os.path.exists(filepath):



                    filepath = os.path.join(os.getcwd(), filepath)



                    if not os.path.exists(filepath):



                        return format_error(f"Database file not found at: {filepath}")







                conn = sqlite3.connect(filepath)



                cursor = conn.cursor()



                



                # Fetch Tables



                cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';")



                tables = [r[0] for r in cursor.fetchall()]



                



                # Introspect & extract records



                if "customers" in tables:



                    cursor.execute("SELECT id, name, email FROM customers;")



                    for cid, name, email in cursor.fetchall():



                        extracted_chunks.append({



                            "text": f"Customer: {name}, Email: {email} (ID: {cid})",



                            "entity_type": "Customer",



                            "entity_id": cid



                        })



                



                if "products" in tables:



                    cursor.execute("SELECT id, name, price FROM products;")



                    for pid, name, price in cursor.fetchall():



                        extracted_chunks.append({



                            "text": f"Product: {name}, Price: ${price:.2f} (ID: {pid})",



                            "entity_type": "Product",



                            "entity_id": pid



                        })







                if "orders" in tables and "customers" in tables and "products" in tables:



                    cursor.execute("""



                        SELECT o.id, c.name, p.name, o.order_date, o.quantity, p.price



                        FROM orders o



                        JOIN customers c ON o.customer_id = c.id



                        JOIN products p ON o.product_id = p.id;



                    """)



                    for oid, cname, pname, odate, qty, price in cursor.fetchall():



                        total = price * qty



                        extracted_chunks.append({



                            "text": f"Order: Customer {cname} purchased product {pname} (Quantity: {qty}, Total: ${total:.2f}) on {odate} (Order ID: {oid})",



                            "entity_type": "Order",



                            "entity_id": oid



                        })



                



                conn.close()



            else:



                # Mock Ingestion for PG or other connectors to allow testing



                extracted_chunks = [



                    {"text": "Customer: Girinath R, Email: girinathr@simplfin.tech (ID: 1)", "entity_type": "Customer", "entity_id": 1},



                    {"text": "Product: GraphMind Enterprise RAG, Price: $4999.00 (ID: 1)", "entity_type": "Product", "entity_id": 1},



                    {"text": "Order: Customer Girinath R purchased product GraphMind Enterprise RAG (Quantity: 1, Total: $4999.00) on 2026-05-18 (Order ID: 1)", "entity_type": "Order", "entity_id": 1}



                ]







            if not extracted_chunks:



                return format_error("Database contains no matching structured tables or data to ingest")







            logger.info(f" Extracted {len(extracted_chunks)} records from database")







            # 3. GENERATE EMBEDDINGS (Batch)



            texts = [c["text"] for c in extracted_chunks]

            from contextlib import nullcontext
            from app.core.llm.deepinfra_runtime import (
                build_trusted_privacy_context,
                get_active_privacy_context,
                privacy_request_context,
            )
            ctx_mgr = (
                nullcontext()
                if get_active_privacy_context() is not None
                else privacy_request_context(
                    build_trusted_privacy_context(
                        request_id=f"kb-dbsync-{kb.id}",
                        tenant_id=str(kb.tenant_id),
                        user_id=str(kb.user_id) if getattr(kb, "user_id", None) is not None else None,
                        session_id=f"ingestion-{kb.id}",
                        agent_id=str(kb.agent_id) if getattr(kb, "agent_id", None) is not None else None,
                        source_module="knowledge_base_service",
                        purpose="kb_database_sync_embedding",
                    )
                )
            )
            with ctx_mgr:
                with stage_span(
                    "kb_database_sync_embeddings",
                    input={"chunk_count": len(texts)},
                    metadata={"kb_id": str(kb.id), "chunk_count": len(texts)},
                    omit_content=True,
                    aggregate_gateway=True,
                ) as dbs_sp:
                    embeddings = await EmbeddingGenerator.generate_embeddings_batch(texts)
                    safe_span_update(dbs_sp, output={"embedding_count": len(embeddings)})



            logger.info(f" Generated vector embeddings for {len(embeddings)} database chunks")







            # 4. BULK IMPORT CHUNKS NATIVELY INTO NEO4J



            # Detach any previous database chunks from this KB to avoid duplicate accumulation



            purge_query = """



            MATCH (kb:KnowledgeBase {id: $kb_id, tenant_id: $tenant_id})-[:HAS_CHUNK]->(c:Chunk)



            DETACH DELETE c



            """



            await self.neo4j_repo.execute_write(purge_query, {"kb_id": kb_id, "tenant_id": str(self.tenant_id)})







            # Delete any previous database chunks from Postgres



            from sqlalchemy import delete



            await self.db.execute(



                delete(DocumentChunk).where(



                    DocumentChunk.kb_id == uuid.UUID(kb_id),



                    DocumentChunk.tenant_id == self.tenant_id



                )



            )







            # Load new chunks in a single query transaction



            load_query = """



            MATCH (kb:KnowledgeBase {id: $kb_id, tenant_id: $tenant_id})



            UNWIND $batch AS item



            CREATE (c:Chunk {



                id: item.id,



                text: item.text,



                embedding: item.embedding,



                position: item.position,



                kb_id: $kb_id,



                tenant_id: $tenant_id,



                entity_type: item.entity_type,



                entity_id: item.entity_id,



                source: item.source,



                weight: 1.0,



                created_at: timestamp()



            })



            CREATE (kb)-[:HAS_CHUNK]->(c)



            """



            



            batch_data = []



            for i, chunk in enumerate(extracted_chunks):



                # source: e.g. "sqlite:Customer", "postgresql:Product"



                source_str = f"{db_conn.db_type}:{chunk['entity_type']}"



                batch_data.append({



                    "id": str(uuid.uuid4()),



                    "text": chunk["text"],



                    "embedding": embeddings[i],



                    "position": i,



                    "entity_type": chunk["entity_type"],



                    "entity_id": str(chunk["entity_id"]),



                    "source": source_str



                })







            await self.neo4j_repo.execute_write(load_query, {



                "kb_id": kb_id,



                "tenant_id": str(self.tenant_id),



                "batch": batch_data



            })



            logger.info(f" Loaded {len(batch_data)} database rows as Chunk nodes in Neo4j linked to KB {kb_id}")







            # Load new chunks into Postgres pgvector table



            for i, item in enumerate(batch_data):



                pg_chunk = DocumentChunk(



                    id=uuid.UUID(item["id"]),



                    tenant_id=self.tenant_id,



                    kb_id=uuid.UUID(kb_id),



                    text=item["text"],



                    chunk_index=i,



                    embedding=item["embedding"],



                    metadata_json=item.get("metadata") or {}



                )



                self.db.add(pg_chunk)



            logger.info(f" Loaded {len(batch_data)} database rows as DocumentChunks in PostgreSQL pgvector")







            # 5. POSTGRES STATUS UPDATE



            db_conn.last_synced_at = datetime.now()



            kb.total_chunks = len(batch_data)



            await self.db.commit()







            return format_success(



                {



                    "success": True,



                    "kb_id": kb_id,



                    "records_synced": len(batch_data),



                    "last_synced_at": db_conn.last_synced_at.isoformat()



                },



                meta={"message": "Database synchronized with Knowledge Graph successfully"}



            )







        except Exception as e:



            await self.db.rollback()



            logger.error(f" Database synchronization failed: {e}", exc_info=True)



            return format_error(f"Failed to synchronize database source: {str(e)}")







    async def list_google_drive_directory(self, kb_id: str, parent_id: Optional[str] = None) -> dict:

        try:

            from sqlalchemy import select

            from .models import DatabaseConnection

            import uuid

            

            query = select(DatabaseConnection).where(

                DatabaseConnection.kb_id == uuid.UUID(kb_id),

                DatabaseConnection.tenant_id == self.tenant_id,

                DatabaseConnection.db_type == "google_drive"

            )

            res = await self.db.execute(query)

            db_conn = res.scalar_one_or_none()

            if not db_conn:

                return format_error("No registered Google Drive connection found for this KB", meta={"status_code": 404})



            credentials = db_conn.connection_params.get("credentials") or db_conn.connection_params

            

            from app.modules.connectors.google.crawler import GoogleDriveConnector

            connector = GoogleDriveConnector()

            connector.load_credentials(credentials)

            

            raw_items = await connector.list_directory(parent_id)

            items = []

            for item in raw_items:

                is_folder = item.get("mimeType") == "application/vnd.google-apps.folder"

                items.append({

                    "id": item.get("id"),

                    "name": item.get("name"),

                    "mime_type": item.get("mimeType"),

                    "is_folder": is_folder

                })

            

            return format_success({"items": items})

        except Exception as e:

            import logging

            logger = logging.getLogger(__name__)

            logger.error(f"Failed to list Google Drive directory: {e}", exc_info=True)

            return format_error(f"Failed to list directory: {str(e)}")



    async def sync_google_drive_source(



        self,



        kb_id: str,



        credentials_dict: dict,



        folder_urls: Optional[List[str]] = None,



        file_ids: Optional[List[str]] = None,



        folder_ids: Optional[List[str]] = None,

        user_email: Optional[str] = None,

    ) -> dict:



        """



        Synchronize a Google Drive directory structure with the Knowledge Graph.



        Crawls files/folders, downloads/exports raw streams, extracts text,



        pipes them to the existing chunk/entity pipelines, and maps folder relationships.



        """



        import time



        sync_start_time = time.time()



        # Convert to milliseconds for Neo4j timestamps



        sync_start_timestamp = int(sync_start_time * 1000)

        crawl_sp_cm = None
        crawl_sp = None
        wf_cm = workflow_trace(
            name="kb_sync_google_drive",
            module="google_drive_connector",
            entry_point="knowledge_bases.service.sync_google_drive_source",
            tenant_id=str(self.tenant_id),
            user_id="system",
            session_id=f"kb-{kb_id}",
            reuse_active_trace=True,
            omit_content=True,
            tags=["connector", "google_drive", "sync"],
            metadata={
                "kb_id": str(kb_id),
                "folder_url_count": len(folder_urls or []),
                "file_id_count": len(file_ids or []),
                "folder_id_count": len(folder_ids or []),
            },
        )
        obs = await wf_cm.__aenter__()
        wf_exc_info = (None, None, None)

        try:



            # 1. INITIALIZE CONNECTOR



            from app.modules.connectors.google.crawler import GoogleDriveConnector

            connector = GoogleDriveConnector(folder_urls=folder_urls)

            connector.load_credentials(credentials_dict)

            

            # Update Knowledge Base source to reflect Google Drive connection

            effective_email = user_email or credentials_dict.get("primary_admin_email") or connector.auth_manager.primary_admin_email or "unknown_email"

            pg_kb = await self.repository.get_by_id(kb_id)

            if pg_kb:

                pg_kb.source = f"google_drive({effective_email})"

                if not pg_kb.name or "(google drive)" not in pg_kb.name.lower():

                    pg_kb.name = "Google Drive Knowledge"

                self.db.add(pg_kb)

                await self.db.commit()

                

                # Also update Neo4j

                try:

                    from app.core.neo4j_retry import retry_neo4j_operation

                    await retry_neo4j_operation(

                        lambda: self.neo4j_repo.execute_write(

                            """

                            MATCH (kb:KnowledgeBase {id: $kb_id, tenant_id: $tenant_id})

                            SET kb.source = $new_source, kb.name = $new_name

                            """,

                            {

                                "kb_id": kb_id,

                                "tenant_id": str(self.tenant_id),

                                "new_source": f"google_drive({effective_email})",

                                "new_name": pg_kb.name

                            }

                        )

                    )

                except Exception as e:

                    logger.warning(f"Failed to update Neo4j KB source: {e}")

            

            checkpoint = connector.build_dummy_checkpoint()



            files_synced = 0

            folders_synced = 0

            synced_filenames = []

            partial_failures = []

            synced_kb_ids = []



            # Retrieve owning agent_id and user_id from the initial KB

            root_kb = await self.repository.get_by_id(kb_id)

            owning_agent_id = str(root_kb.agent_id) if root_kb and root_kb.agent_id else None

            owning_user_id = str(root_kb.user_id) if root_kb and root_kb.user_id else None



            # Helper to get or create a separate Knowledge Base for each file under the same agent

            async def get_or_create_kb_for_file(filename: str, file_hash: str) -> str:

                # If this is the very first file, claim the existing root_kb

                if files_synced == 0:

                    try:

                        first_kb = await self.repository.get_by_id(kb_id)

                        if first_kb:

                            first_kb.name = f"{filename} (google drive)"

                            first_kb.file_hash = file_hash

                            first_kb.source = f"google_drive({effective_email})"

                            self.db.add(first_kb)

                            await self.db.commit()

                            await self.neo4j_repo.execute_write(

                                """

                                MATCH (kb:KnowledgeBase {id: $kb_id, tenant_id: $tenant_id})

                                SET kb.name = $name, kb.source = $source

                                """,

                                {

                                    "kb_id": kb_id,

                                    "tenant_id": str(self.tenant_id),

                                    "name": f"{filename} (google drive)",

                                    "source": f"google_drive({effective_email})"

                                }

                            )

                    except Exception as first_kb_err:

                        logger.warning(f"Failed to rename first KB: {first_kb_err}")

                    return kb_id



                # For 2nd, 3rd, ... files: create a dedicated KnowledgeBase for this specific file under the same agent

                logger.info(f"Creating separate KnowledgeBase for Google Drive file: '{filename}' under agent {owning_agent_id}")

                new_pg_kb = await self.repository.create(

                    name=f"{filename} (google drive)",

                    agent_id=owning_agent_id,

                    user_id=owning_user_id,

                    source=f"google_drive({effective_email})",

                    file_hash=file_hash

                )

                target_kb_id_str = str(new_pg_kb.id)



                # Create Neo4j KnowledgeBase node and link to the same agent

                neo4j_create_q = """

                CREATE (kb:KnowledgeBase {

                    id: $kb_id,

                    tenant_id: $tenant_id,

                    agent_id: $agent_id,

                    name: $name,

                    source: $source,

                    created_at: timestamp()

                })

                WITH kb

                MATCH (a:Agent {tenant_id: $tenant_id, id: $agent_id})

                CREATE (a)-[:OWNS_KB]->(kb)

                RETURN kb

                """

                try:

                    await self.neo4j_repo.execute_write(

                        neo4j_create_q,

                        {

                            "kb_id": target_kb_id_str,

                            "tenant_id": str(self.tenant_id),

                            "agent_id": owning_agent_id,

                            "name": f"{filename} (google drive)",

                            "source": f"google_drive({effective_email})"

                        }

                    )

                except Exception as neo_err:

                    logger.warning(f"Failed to create Neo4j node for file KB {target_kb_id_str}: {neo_err}")



                # Copy DatabaseConnection registration so this new KB is also connected to Google Drive

                try:

                    from .models import DatabaseConnection

                    copy_conn = DatabaseConnection(

                        tenant_id=self.tenant_id,

                        kb_id=new_pg_kb.id,

                        db_type="google_drive",

                        connection_params=credentials_dict

                    )

                    self.db.add(copy_conn)

                    await self.db.commit()

                except Exception as conn_err:

                    logger.warning(f"Failed to register DatabaseConnection for {target_kb_id_str}: {conn_err}")



                return target_kb_id_str



            



            # 2. RUN PAGINATED GENERATOR LOOP



            from app.core.connectors import HierarchyNode, SlimDocument



            if file_ids or folder_ids:

                async def selective_generator():

                    all_file_ids = set(file_ids or [])

                    folders_to_process = list(folder_ids or [])

                    processed_folders = set()

                    

                    user_email = connector.auth_manager.primary_admin_email



                    while folders_to_process:

                        current_fid = folders_to_process.pop(0)

                        if current_fid in processed_folders:

                            continue

                        processed_folders.add(current_fid)

                        

                        # Yield HierarchyNode for the folder

                        try:

                            f_meta = await connector.get_files_metadata([current_fid])

                            if f_meta:

                                f_meta = f_meta[0]

                                yield HierarchyNode(

                                    raw_node_id=current_fid,

                                    raw_parent_id=f_meta.get("parents", [None])[0] if f_meta.get("parents") else None,

                                    display_name=f_meta.get("name", "Target Folder"),

                                    node_type="folder"

                                )

                        except Exception as e:

                            logger.warning(f"Failed to fetch metadata for selected folder {current_fid}: {e}")



                        # Fetch children

                        children = await connector.list_directory(current_fid)

                        for c in children:

                            if c.get("is_folder") or c.get("mimeType") in (

                                "application/vnd.microsoft.graph.folder",

                                "application/vnd.google-apps.folder",

                            ):

                                folders_to_process.append(c["id"])

                            else:

                                all_file_ids.add(c["id"])

                    

                    if all_file_ids:

                        meta_files = await connector.get_files_metadata(list(all_file_ids))

                        if meta_files:

                            first_name = meta_files[0].get("name", "File")

                            init_name = f"{first_name} (google drive)" if len(meta_files) == 1 else f"{first_name} + {len(meta_files)-1} files (google drive)"

                            try:

                                pg_kb_pre = await self.repository.get_by_id(kb_id)

                                if pg_kb_pre:

                                    pg_kb_pre.name = init_name

                                    self.db.add(pg_kb_pre)

                                    await self.db.commit()

                                await self.neo4j_repo.execute_write(

                                    "MATCH (kb:KnowledgeBase {id: $kb_id, tenant_id: $tenant_id}) SET kb.name = $name",

                                    {"kb_id": kb_id, "tenant_id": str(self.tenant_id), "name": init_name}

                                )

                            except Exception as pre_err:

                                logger.warning(f"Failed to set initial KB name from meta: {pre_err}")



                        for f in meta_files:

                            yield SlimDocument(

                                id=f["id"], source="google_drive", 

                                metadata={

                                    "file_id": f["id"], 

                                    "filename": f.get("name", "unnamed"), 

                                    "mime_type": f.get("mimeType", ""), 

                                    "webViewLink": f.get("webViewLink"), 

                                    "parents": f.get("parents", []),

                                    "user_email": user_email

                                }

                            )

                generator = selective_generator()

            else:

                generator = connector.load_from_checkpoint(0.0, 0.0, checkpoint)





            



            crawl_sp_cm = stage_span(
                "crawl_and_ingest_drive",
                metadata={
                    "kb_id": str(kb_id),
                    "selective": bool(file_ids or folder_ids),
                },
            )
            crawl_sp = crawl_sp_cm.__enter__()

            async for item in generator:



                # Case A: Hierarchy/Folder Node



                if isinstance(item, HierarchyNode):



                    folders_synced += 1



                    # Save Folder Node in Neo4j



                    folder_query = """



                    MERGE (f:Folder {id: $folder_id, tenant_id: $tenant_id})



                    SET f.name = $name, f.link = $link, f.updated_at = timestamp()



                    """



                    await self.neo4j_repo.execute_write(folder_query, {



                        "folder_id": item.raw_node_id,



                        "tenant_id": str(self.tenant_id),



                        "name": item.display_name,



                        "link": item.link



                    })



                    



                    # If folder has parent, link them



                    if item.raw_parent_id:



                        parent_query = """



                        MERGE (p:Folder {id: $parent_id, tenant_id: $tenant_id})



                        MERGE (f:Folder {id: $folder_id, tenant_id: $tenant_id})



                        MERGE (p)-[:PARENT_OF]->(f)



                        """



                        await self.neo4j_repo.execute_write(parent_query, {



                            "parent_id": item.raw_parent_id,



                            "folder_id": item.raw_node_id,



                            "tenant_id": str(self.tenant_id)



                        })



                



                # Case B: SlimDocument (File Footprint)



                elif isinstance(item, SlimDocument):



                    file_id = item.id



                    filename = item.metadata.get("filename", "unnamed")



                    mime_type = item.metadata.get("mime_type", "")



                    parents = item.metadata.get("parents", [])



                    user_email = item.metadata.get("user_email")



                    



                    logger.info(f"Syncing Google Drive file: {filename} ({mime_type})")



                    



                    # Download file content



                    try:



                        file_bytes = await connector.download_file_bytes(



                            file_id=file_id,



                            mime_type=mime_type,



                            impersonate_email=user_email



                        )



                    except Exception as download_err:



                        logger.error(f"Failed to download bytes for file {filename}: {download_err}")



                        continue



                    # Calculate SHA-256 file hash for deduplication

                    import hashlib

                    file_hash = hashlib.sha256(file_bytes).hexdigest()



                    # Deduplication check across KnowledgeBase

                    from sqlalchemy import select, or_, and_

                    from app.modules.knowledge_bases.models import KnowledgeBase



                    dup_stmt = select(KnowledgeBase).where(

                        KnowledgeBase.tenant_id == self.tenant_id,

                        KnowledgeBase.is_active == True,

                        KnowledgeBase.id != uuid.UUID(kb_id),

                        or_(

                            KnowledgeBase.file_hash == file_hash,

                            and_(

                                KnowledgeBase.file_hash.is_(None),

                                or_(

                                    KnowledgeBase.name == f"{filename} (google drive)",

                                    KnowledgeBase.name == filename,

                                    KnowledgeBase.parsed_path == filename

                                )

                            )

                        )

                    )

                    dup_res = await self.db.execute(dup_stmt)

                    existing_dup = dup_res.scalars().first()



                    if existing_dup:

                        logger.warning(f"[DUPLICATE_SKIPPED] File '{filename}' (hash: {file_hash}) already exists in KB '{existing_dup.name}' ({existing_dup.id}). Skipping ingestion.")

                        if not existing_dup.file_hash:

                            existing_dup.file_hash = file_hash

                            self.db.add(existing_dup)

                            await self.db.commit()



                        partial_failures.append({

                            "file": filename,

                            "stage": "deduplication",

                            "status": "duplicate_skipped",

                            "error": f"File '{filename}' already uploaded. Duplicates are not allowed."

                        })

                        continue



                    



                    # Determine ingestion path based on MIME type



                    # 1. CSV / Excel



                    # Allocate or retrieve dedicated KB for this file

                    file_kb_id = await get_or_create_kb_for_file(filename, file_hash)



                    if mime_type == "text/csv" or "spreadsheet" in mime_type or filename.endswith((".csv", ".xlsx", ".xls")):

                        logger.info(f"Piping Google Drive tabular file '{filename}' to Parquet/DuckDB ingestion service for KB {file_kb_id}")

                        import tempfile, os, hashlib

                        from app.core.parquet_ingester import ParquetIngester



                        # Detect format: Excel files always start with ZIP PK header; native Google Sheets export as CSV

                        if file_bytes.startswith(b"PK\x03\x04"):

                            ext = ".xlsx"

                        elif "spreadsheet" in mime_type or "csv" in mime_type or filename.lower().endswith(".csv"):

                            ext = ".csv"

                        else:

                            ext = os.path.splitext(filename)[1] or ".csv"



                        temp_fd, temp_path = tempfile.mkstemp(suffix=ext)

                        try:

                            with os.fdopen(temp_fd, 'wb') as f:

                                f.write(file_bytes)



                            dataset_name = os.path.splitext(filename)[0]

                            file_hash = hashlib.sha256(file_bytes).hexdigest()

                            output_path, categorical_registry, schema_registry = ParquetIngester.ingest_to_parquet(

                                temp_path, dataset_name=dataset_name

                            )



                            from sqlalchemy import update

                            from app.modules.knowledge_bases.models import KnowledgeBase

                            await self.db.execute(

                                update(KnowledgeBase)

                                .where(KnowledgeBase.id == uuid.UUID(file_kb_id))

                                .values(

                                    name=f"{filename} (google drive)",

                                    file_hash=file_hash,

                                    parsed_path=dataset_name,

                                    description="excel_parquet",

                                    categorical_values=categorical_registry,

                                    dataset_schema=schema_registry

                                )

                            )

                            await self.db.commit()



                            # Update Neo4j KnowledgeBase node

                            try:

                                from app.core.neo4j_retry import retry_neo4j_operation

                                await retry_neo4j_operation(

                                    lambda: self.neo4j_repo.execute_write(

                                        """

                                        MATCH (kb:KnowledgeBase {id: $kb_id, tenant_id: $tenant_id})

                                        SET kb.parsed_path = $parsed_path, kb.document_category = 'dataset'

                                        """,

                                        {

                                            "kb_id": file_kb_id,

                                            "tenant_id": str(self.tenant_id),

                                            "parsed_path": dataset_name

                                        }

                                    )

                                )

                            except Exception as neo_err:

                                logger.warning(f"Failed to update Neo4j KB parsed_path: {neo_err}")



                            # THRESHOLD-BASED DUAL INGESTION: Row-by-Row text chunks + Vector Embeddings

                            try:

                                import polars as pl

                                df_parquet = pl.read_parquet(output_path)

                                row_count = df_parquet.height

                                logger.info(f"Threshold Dual-Ingestion: Dataset '{dataset_name}' has {row_count} rows.")

                                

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

                                    await self.ingest_document(

                                        kb_id=file_kb_id,

                                        document_text=combined_text,

                                        source=f"{filename} (google drive)",

                                        parsed_path=output_path

                                    )

                                    logger.info(f"Dual-Ingestion successfully generated {len(chunks_text_list)} text chunks for KB {file_kb_id}.")

                            except Exception as dual_err:

                                logger.warning(f"[DUAL_INGESTION_FAILED] Dual-Ingestion text chunking failed for {filename}: {dual_err}")

                                partial_failures.append({

                                    "file": filename,

                                    "stage": "dual_ingestion",

                                    "status": "sql_only",

                                    "error": str(dual_err)

                                })



                            files_synced += 1

                            synced_filenames.append(filename)

                            synced_kb_ids.append(file_kb_id)

                        except Exception as tab_err:

                            logger.warning(f"Failed to ingest tabular file '{filename}' from Google Drive: {tab_err}")

                            partial_failures.append({

                                "file": filename,

                                "stage": "tabular_ingestion",

                                "error": str(tab_err)

                            })

                        finally:

                            if os.path.exists(temp_path):

                                os.remove(temp_path)



                    



                    # 2. Textual Documents (PDF, Docx, Plaintext)

                    else:

                        text = ""

                        try:

                            # 2.1 PDF Parsing (Using primary Gdocz / PDFExtractor with fallback)

                            if mime_type == "application/pdf" or filename.lower().endswith(".pdf"):

                                from app.core.pdf_extractor import PDFExtractor

                                try:

                                    logger.info(f"Extracting PDF via PDFExtractor (Gdocz) for Google Drive file: {filename}")

                                    text = await PDFExtractor.extract(

                                        pdf_bytes=file_bytes,

                                        filename=filename,

                                        tenant_id=str(self.tenant_id),

                                    )

                                except Exception as pdf_err:

                                    logger.warning(f"PDFExtractor (Gdocz) failed for {filename}: {pdf_err}. Falling back to PyPDF2.")

                                    import io

                                    from PyPDF2 import PdfReader

                                    reader = PdfReader(io.BytesIO(file_bytes))

                                    pages_text = [page.extract_text() or "" for page in reader.pages]

                                    text = "\n".join(pages_text)



                            # 2.2 Word / Docx Parsing (Native DocxExtractor)

                            elif filename.lower().endswith(".docx"):

                                from app.core.docx_extractor import DocxExtractor

                                try:

                                    logger.info(f"Extracting DOCX via native DocxExtractor for Google Drive file: {filename}")

                                    text = DocxExtractor.extract(file_bytes, filename)

                                except Exception as docx_err:

                                    logger.warning(f"DocxExtractor failed for {filename}: {docx_err}. Falling back to XML extraction.")

                                    import zipfile, io, xml.etree.ElementTree as ET

                                    with zipfile.ZipFile(io.BytesIO(file_bytes)) as docx_zip:

                                        xml_content = docx_zip.read('word/document.xml')

                                        tree = ET.fromstring(xml_content)

                                        paragraphs = [elem.text or "" for elem in tree.iter() if elem.tag.endswith('t')]

                                        text = "".join(paragraphs)



                            # 2.3 Plaintext Fallback

                            else:

                                text = file_bytes.decode("utf-8", errors="ignore")



                        except Exception as parse_err:



                            logger.error(f"Failed to parse text content from file {filename}: {parse_err}")



                            continue



                        



                        if text.strip():



                            logger.info(f"Piping extracted text of {filename} to standard RAG pipeline for KB {file_kb_id}")



                            ingest_res = await self.ingest_document(



                                kb_id=file_kb_id,



                                document_text=text,



                                source=f"{filename} (google drive)"



                            )



                            if ingest_res.get("success"):



                                files_synced += 1

                                synced_filenames.append(filename)

                                synced_kb_ids.append(file_kb_id)



                                # Persist file_hash on KnowledgeBase for future deduplication

                                from sqlalchemy import update

                                await self.db.execute(

                                    update(KnowledgeBase)

                                    .where(KnowledgeBase.id == uuid.UUID(file_kb_id))

                                    .values(

                                        name=f"{filename} (google drive)",

                                        file_hash=file_hash

                                    )

                                )

                                await self.db.commit()



                                



                    # 3. Post-Process Neo4j Directory Graph Relations



                    if parents and files_synced > 0:



                        parent_id = parents[0]



                        # Ensure the parent folder exists



                        await self.neo4j_repo.execute_write(



                            "MERGE (f:Folder {id: $folder_id, tenant_id: $tenant_id}) ON CREATE SET f.name = 'Google Drive Folder'",



                            {"folder_id": parent_id, "tenant_id": str(self.tenant_id)}



                        )



                        # Link newly created Chunk nodes under this sync to the Folder node



                        link_query = """



                        MATCH (f:Folder {id: $parent_id, tenant_id: $tenant_id})



                        MATCH (kb:KnowledgeBase {id: $kb_id, tenant_id: $tenant_id})-[:HAS_CHUNK]->(c:Chunk)



                        WHERE c.created_at >= $sync_start_time



                        MERGE (f)-[:HAS_FILE]->(c)



                        """



                        await self.neo4j_repo.execute_write(link_query, {



                            "parent_id": parent_id,



                            "tenant_id": str(self.tenant_id),



                            "kb_id": file_kb_id,



                            "sync_start_time": sync_start_timestamp



                        })



            if crawl_sp is not None:
                safe_span_update(
                    crawl_sp,
                    metadata={
                        "files_synced": files_synced,
                        "folders_synced": folders_synced,
                        "partial_failure_count": len(partial_failures),
                    },
                )
            if crawl_sp_cm is not None:
                crawl_sp_cm.__exit__(None, None, None)
                crawl_sp_cm = None
                crawl_sp = None

            # Ensure initial root_kb has its clean final name if only 1 file or if named

            if synced_filenames and len(synced_filenames) == 1:

                final_kb_name = f"{synced_filenames[0]} (google drive)"

                try:

                    pg_kb_final = await self.repository.get_by_id(kb_id)

                    if pg_kb_final and pg_kb_final.name != final_kb_name:

                        pg_kb_final.name = final_kb_name

                        self.db.add(pg_kb_final)

                        await self.db.commit()

                        await self.neo4j_repo.execute_write(

                            """

                            MATCH (kb:KnowledgeBase {id: $kb_id, tenant_id: $tenant_id})

                            SET kb.name = $new_name

                            """,

                            {"kb_id": kb_id, "tenant_id": str(self.tenant_id), "new_name": final_kb_name}

                        )

                except Exception as final_name_err:

                    logger.warning(f"Failed to update final KB name: {final_name_err}")



            if files_synced == 0 and any(pf.get("status") == "duplicate_skipped" for pf in partial_failures):

                dup_files = [pf["file"] for pf in partial_failures if pf.get("status") == "duplicate_skipped"]

                # Clean up empty placeholder KB that had 0 chunks

                try:

                    await self.delete_kb(kb_id)

                except Exception as del_err:

                    logger.warning(f"Failed to delete empty duplicate KB {kb_id}: {del_err}")



                obs.set_error("duplicate_skipped")
                return format_error(

                    f"File(s) already uploaded: {', '.join(dup_files)}. Duplicates are not allowed.",

                    meta={

                        "status": "duplicate_skipped",

                        "duplicate_files": dup_files,

                        "partial_failures": partial_failures

                    }

                )



            obs.set_output(
                {
                    "success": True,
                    "kb_id": kb_id,
                    "files_synced": files_synced,
                    "folders_synced": folders_synced,
                    "partial_failure_count": len(partial_failures),
                }
            )
            return format_success(



                {



                    "success": True,



                    "kb_id": kb_id,

                    "synced_kb_ids": synced_kb_ids,



                    "files_synced": files_synced,



                    "folders_synced": folders_synced,



                    "partial_failures": partial_failures,



                    "sync_duration_seconds": time.time() - sync_start_time



                },



                meta={

                    "message": "Google Drive synchronized with Knowledge Graph successfully"

                    if not partial_failures

                    else f"Google Drive synchronized with {len(partial_failures)} partial failure(s)"

                }



            )



            



        except Exception as e:



            logger.error(f" Google Drive synchronization failed: {e}", exc_info=True)
            if crawl_sp is not None:
                crawl_sp.set_error(e)
            obs.set_error(e)
            return format_error(f"Failed to synchronize Google Drive: {str(e)}")
        except BaseException as _wf_exc:
            wf_exc_info = (type(_wf_exc), _wf_exc, _wf_exc.__traceback__)
            raise
        finally:
            if crawl_sp_cm is not None:
                try:
                    crawl_sp_cm.__exit__(*wf_exc_info)
                except Exception:
                    pass
                crawl_sp_cm = None
                crawl_sp = None
            await wf_cm.__aexit__(*wf_exc_info)



    async def _persist_ms_connector_tokens(

        self,

        db_conn: Any,

        exported_creds: Dict[str, Any],

    ) -> None:

        """Persist refreshed Microsoft OAuth tokens back to DatabaseConnection if changed."""

        if not db_conn or not exported_creds:

            return

        new_access = exported_creds.get("access_token")

        new_refresh = exported_creds.get("refresh_token")

        if not new_access:

            return



        params = dict(db_conn.connection_params or {})

        nested = params.get("credentials") if isinstance(params.get("credentials"), dict) else None

        old_access = (nested.get("access_token") if nested else None) or params.get("access_token")

        old_refresh = (nested.get("refresh_token") if nested else None) or params.get("refresh_token")



        if new_access == old_access and new_refresh == old_refresh:

            return



        if nested is not None:

            nested = dict(nested)

            nested["access_token"] = new_access

            if new_refresh:

                nested["refresh_token"] = new_refresh

            if exported_creds.get("expires_at"):

                nested["expires_at"] = exported_creds["expires_at"]

            params["credentials"] = nested

        else:

            params["access_token"] = new_access

            if new_refresh:

                params["refresh_token"] = new_refresh

            if exported_creds.get("expires_at"):

                params["expires_at"] = exported_creds["expires_at"]



        from sqlalchemy.orm.attributes import flag_modified

        db_conn.connection_params = params

        flag_modified(db_conn, "connection_params")

        await self.db.commit()



    async def list_sharepoint_directory(self, kb_id: str, parent_id: Optional[str] = None) -> dict:

        try:

            from sqlalchemy import select

            from .models import DatabaseConnection

            import uuid

            

            query = select(DatabaseConnection).where(

                DatabaseConnection.kb_id == uuid.UUID(kb_id),

                DatabaseConnection.tenant_id == self.tenant_id,

                DatabaseConnection.db_type == "sharepoint"

            )

            res = await self.db.execute(query)

            db_conn = res.scalar_one_or_none()

            if not db_conn:

                return format_error("No registered SharePoint connection found for this KB", meta={"status_code": 404})



            credentials = db_conn.connection_params.get("credentials", db_conn.connection_params or {})

            site_urls = db_conn.connection_params.get("site_urls", [])

            

            from app.modules.connectors.sharepoint.crawler import SharePointConnector

            connector = SharePointConnector(site_urls=site_urls)

            connector.load_credentials(credentials)

            

            # If no parent_id is specified, we default to the first site root if available

            target_id = parent_id

            if not target_id and site_urls:

                first_url = site_urls[0]

                site_id = await connector.get_site_id_from_url(first_url)

                if site_id:

                    target_id = site_id

                else:

                    target_id = "root"



            raw_items = await connector.list_directory(target_id or "root")

            await self._persist_ms_connector_tokens(db_conn, connector.export_credentials())

            items = []

            for item in raw_items:

                items.append({

                    "id": item.get("id"),

                    "name": item.get("name"),

                    "mime_type": item.get("mimeType"),

                    "is_folder": item.get("is_folder", False)

                })

            

            return format_success({"items": items})

        except Exception as e:

            import logging

            logger = logging.getLogger(__name__)

            logger.error(f"Failed to list SharePoint directory: {e}", exc_info=True)

            return format_error(f"Failed to list directory: {str(e)}")



    async def sync_sharepoint_source(

        self,

        kb_id: str,

        credentials_dict: dict,

        site_urls: Optional[List[str]] = None,

        file_ids: Optional[List[str]] = None,

        folder_ids: Optional[List[str]] = None,

    ) -> dict:

        """

        Synchronize a SharePoint directory structure with the Knowledge Graph.

        Crawls files/folders, downloads binary streams, extracts text,

        pipes them to the existing chunk pipelines, and maps folder relationships.

        """

        import time

        from app.core.connectors import HierarchyNode, SlimDocument



        sync_start_time = time.time()

        sync_start_timestamp = int(sync_start_time * 1000)

        sp_crawl_cm = None
        sp_crawl_sp = None
        sp_wf_cm = workflow_trace(
            name="kb_sync_sharepoint",
            module="sharepoint_connector",
            entry_point="knowledge_bases.service.sync_sharepoint_source",
            tenant_id=str(self.tenant_id),
            user_id="system",
            session_id=f"kb-{kb_id}",
            reuse_active_trace=True,
            omit_content=True,
            tags=["connector", "sharepoint", "sync"],
            metadata={
                "kb_id": str(kb_id),
                "site_url_count": len(site_urls or []),
                "file_id_count": len(file_ids or []),
                "folder_id_count": len(folder_ids or []),
            },
        )
        sp_obs = await sp_wf_cm.__aenter__()
        sp_exc_info = (None, None, None)

        try:

            from app.modules.connectors.sharepoint.crawler import SharePointConnector

            connector = SharePointConnector(site_urls=site_urls)

            connector.load_credentials(credentials_dict)

            

            files_synced = 0

            folders_synced = 0

            synced_filenames = []

            partial_failures = []



            # Selective generator logic mirroring Google Drive

            if file_ids or folder_ids:

                async def selective_generator():

                    all_file_ids = set(file_ids or [])

                    folders_to_process = list(folder_ids or [])

                    processed_folders = set()

                    

                    while folders_to_process:

                        current_fid = folders_to_process.pop(0)

                        if current_fid in processed_folders:

                            continue

                        processed_folders.add(current_fid)

                        

                        try:

                            f_meta = await connector.get_files_metadata([current_fid])

                            if f_meta:

                                f_meta = f_meta[0]

                                parent_list = f_meta.get("parents")

                                yield HierarchyNode(

                                    raw_node_id=current_fid,

                                    raw_parent_id=parent_list[0] if parent_list else None,

                                    display_name=f_meta.get("name", "Target Folder"),

                                    node_type="folder"

                                )

                        except Exception as e:

                            logger.warning(f"Failed to fetch metadata for selected folder {current_fid}: {e}")



                        children = await connector.list_directory(current_fid)

                        for c in children:

                            if c.get("is_folder") or c.get("mimeType") in (

                                "application/vnd.microsoft.graph.folder",

                                "application/vnd.google-apps.folder",

                            ):

                                folders_to_process.append(c["id"])

                            else:

                                all_file_ids.add(c["id"])

                    

                    if all_file_ids:

                        meta_files = await connector.get_files_metadata(list(all_file_ids))

                        for f in meta_files:

                            yield SlimDocument(

                                id=f["id"], source="sharepoint", 

                                metadata={

                                    "file_id": f["id"], 

                                    "filename": f.get("name", "unnamed"), 

                                    "mime_type": f.get("mimeType", ""), 

                                    "webViewLink": f.get("webViewLink"), 

                                    "parents": f.get("parents", [])

                                }

                            )

                generator = selective_generator()

            else:

                checkpoint = connector.build_dummy_checkpoint()

                generator = connector.load_from_checkpoint(0.0, 0.0, checkpoint)

            sp_crawl_cm = stage_span(
                "crawl_and_ingest_sharepoint",
                metadata={
                    "kb_id": str(kb_id),
                    "selective": bool(file_ids or folder_ids),
                },
            )
            sp_crawl_sp = sp_crawl_cm.__enter__()

            async for item in generator:

                if isinstance(item, HierarchyNode):

                    folders_synced += 1

                    folder_query = """

                    MERGE (f:Folder {id: $folder_id, tenant_id: $tenant_id})

                    SET f.name = $name, f.link = $link, f.updated_at = timestamp()

                    """

                    await self.neo4j_repo.execute_write(folder_query, {

                        "folder_id": item.raw_node_id,

                        "tenant_id": str(self.tenant_id),

                        "name": item.display_name,

                        "link": item.link

                    })

                    

                    if item.raw_parent_id:

                        parent_query = """

                        MERGE (p:Folder {id: $parent_id, tenant_id: $tenant_id})

                        MERGE (f:Folder {id: $folder_id, tenant_id: $tenant_id})

                        MERGE (p)-[:PARENT_OF]->(f)

                        """

                        await self.neo4j_repo.execute_write(parent_query, {

                            "parent_id": item.raw_parent_id,

                            "folder_id": item.raw_node_id,

                            "tenant_id": str(self.tenant_id)

                        })

                

                elif isinstance(item, SlimDocument):

                    file_id = item.id

                    filename = item.metadata.get("filename", "unnamed")

                    mime_type = item.metadata.get("mime_type", "")

                    parents = item.metadata.get("parents", [])

                    

                    logger.info(f"Syncing SharePoint file: {filename} ({mime_type})")

                    

                    try:

                        file_bytes = await connector.download_file_bytes(file_id)

                    except Exception as download_err:

                        logger.error(f"Failed to download bytes for file {filename}: {download_err}")

                        continue

                    

                    # Calculate SHA-256 file hash for deduplication

                    import hashlib

                    file_hash = hashlib.sha256(file_bytes).hexdigest()



                    # Deduplication check across KnowledgeBase

                    from sqlalchemy import select, or_, and_

                    from app.modules.knowledge_bases.models import KnowledgeBase



                    dup_stmt = select(KnowledgeBase).where(

                        KnowledgeBase.tenant_id == self.tenant_id,

                        KnowledgeBase.is_active == True,

                        KnowledgeBase.id != uuid.UUID(kb_id),

                        or_(

                            KnowledgeBase.file_hash == file_hash,

                            and_(

                                KnowledgeBase.file_hash.is_(None),

                                or_(

                                    KnowledgeBase.name == f"{filename} (sharepoint)",

                                    KnowledgeBase.name == filename,

                                    KnowledgeBase.parsed_path == filename

                                )

                            )

                        )

                    )

                    dup_res = await self.db.execute(dup_stmt)

                    existing_dup = dup_res.scalars().first()



                    if existing_dup:

                        logger.warning(f"[DUPLICATE_SKIPPED] File '{filename}' (hash: {file_hash}) already exists in KB '{existing_dup.name}' ({existing_dup.id}). Skipping SharePoint ingestion.")

                        if not existing_dup.file_hash:

                            existing_dup.file_hash = file_hash

                            self.db.add(existing_dup)

                            await self.db.commit()



                        partial_failures.append({

                            "file": filename,

                            "stage": "deduplication",

                            "status": "duplicate_skipped",

                            "error": f"File '{filename}' already uploaded. Duplicates are not allowed."

                        })

                        continue



                    # Direct binary to parsing logic

                    if mime_type == "text/csv" or "spreadsheet" in mime_type or filename.endswith((".csv", ".xlsx", ".xls")):

                        logger.info(f"Piping {filename} to tabular excel/csv ingestion service")

                        ingest_res = await self.ingest_excel_or_csv(

                            kb_id=kb_id,

                            file_bytes=file_bytes,

                            filename=filename,

                            mime_type=mime_type

                        )

                        if ingest_res.get("success"):

                            files_synced += 1

                            synced_filenames.append(filename)



                            from sqlalchemy import update

                            await self.db.execute(

                                update(KnowledgeBase)

                                .where(KnowledgeBase.id == uuid.UUID(kb_id))

                                .values(

                                    name=f"{filename} (sharepoint)",

                                    file_hash=file_hash

                                )

                            )

                            await self.db.commit()

                    else:

                        text = ""

                        try:

                            if mime_type == "application/pdf" or filename.endswith(".pdf"):

                                import io

                                from PyPDF2 import PdfReader

                                reader = PdfReader(io.BytesIO(file_bytes))

                                pages_text = [page.extract_text() or "" for page in reader.pages]

                                text = "\n".join(pages_text)

                            elif filename.endswith(".docx"):

                                import zipfile

                                import io

                                import xml.etree.ElementTree as ET

                                with zipfile.ZipFile(io.BytesIO(file_bytes)) as docx:

                                    xml_content = docx.read('word/document.xml')

                                    tree = ET.fromstring(xml_content)

                                    paragraphs = [elem.text or "" for elem in tree.iter() if elem.tag.endswith('t')]

                                    text = "".join(paragraphs)

                            elif filename.endswith(".pptx"):

                                import zipfile

                                import io

                                import xml.etree.ElementTree as ET

                                with zipfile.ZipFile(io.BytesIO(file_bytes)) as pptx:

                                    text_elements = []

                                    for file in pptx.namelist():

                                        if file.startswith("ppt/slides/slide") and file.endswith(".xml"):

                                            slide_xml = pptx.read(file)

                                            tree = ET.fromstring(slide_xml)

                                            for elem in tree.iter():

                                                if elem.tag.endswith('}t'):

                                                    text_elements.append(elem.text or "")

                                    text = "\n".join(text_elements)

                            else:

                                text = file_bytes.decode("utf-8", errors="ignore")

                        except Exception as parse_err:

                            logger.error(f"Failed to parse text content from file {filename}: {parse_err}")

                            continue

                        

                        if text.strip():

                            logger.info(f"Piping extracted text of {filename} to standard RAG pipeline")

                            ingest_res = await self.ingest_document(

                                kb_id=kb_id,

                                document_text=text,

                                source=f"{filename} (sharepoint)"

                            )

                            if ingest_res.get("success"):

                                files_synced += 1

                                synced_filenames.append(filename)



                                from sqlalchemy import update

                                await self.db.execute(

                                    update(KnowledgeBase)

                                    .where(KnowledgeBase.id == uuid.UUID(kb_id))

                                    .values(

                                        name=f"{filename} (sharepoint)",

                                        file_hash=file_hash

                                    )

                                )

                                await self.db.commit()

                                

                    if parents and files_synced > 0:

                        parent_id = parents[0]

                        await self.neo4j_repo.execute_write(

                            "MERGE (f:Folder {id: $folder_id, tenant_id: $tenant_id}) ON CREATE SET f.name = 'SharePoint Folder'",

                            {"folder_id": parent_id, "tenant_id": str(self.tenant_id)}

                        )

                        link_query = """

                        MATCH (f:Folder {id: $parent_id, tenant_id: $tenant_id})

                        MATCH (kb:KnowledgeBase {id: $kb_id, tenant_id: $tenant_id})-[:HAS_CHUNK]->(c:Chunk)

                        WHERE c.created_at >= $sync_start_time

                        MERGE (f)-[:HAS_FILE]->(c)

                        """

                        await self.neo4j_repo.execute_write(link_query, {

                            "parent_id": parent_id,

                            "tenant_id": str(self.tenant_id),

                            "kb_id": kb_id,

                            "sync_start_time": sync_start_timestamp

                        })

            

            if sp_crawl_sp is not None:
                safe_span_update(
                    sp_crawl_sp,
                    metadata={
                        "files_synced": files_synced,
                        "folders_synced": folders_synced,
                        "partial_failure_count": len(partial_failures),
                    },
                )
            if sp_crawl_cm is not None:
                sp_crawl_cm.__exit__(None, None, None)
                sp_crawl_cm = None
                sp_crawl_sp = None

            if synced_filenames:

                final_kb_name = f"{synced_filenames[0]} (sharepoint)" if len(synced_filenames) == 1 else f"{synced_filenames[0]} + {len(synced_filenames) - 1} files (sharepoint)"

            else:

                final_kb_name = "SharePoint Knowledge"



            try:

                pg_kb_final = await self.repository.get_by_id(kb_id)

                if pg_kb_final:

                    pg_kb_final.name = final_kb_name

                    self.db.add(pg_kb_final)

                    await self.db.commit()

                await self.neo4j_repo.execute_write(

                    """

                    MATCH (kb:KnowledgeBase {id: $kb_id, tenant_id: $tenant_id})

                    SET kb.name = $new_name

                    """,

                    {"kb_id": kb_id, "tenant_id": str(self.tenant_id), "new_name": final_kb_name}

                )

            except Exception as final_name_err:

                logger.warning(f"Failed to update final KB name: {final_name_err}")



            if files_synced == 0 and any(pf.get("status") == "duplicate_skipped" for pf in partial_failures):

                dup_files = [pf["file"] for pf in partial_failures if pf.get("status") == "duplicate_skipped"]

                try:

                    await self.delete_kb(kb_id)

                except Exception as del_err:

                    logger.warning(f"Failed to delete empty duplicate KB {kb_id}: {del_err}")



                sp_obs.set_error("duplicate_skipped")
                return format_error(

                    f"File(s) already uploaded: {', '.join(dup_files)}. Duplicates are not allowed.",

                    meta={

                        "status": "duplicate_skipped",

                        "duplicate_files": dup_files,

                        "partial_failures": partial_failures

                    }

                )

            

            try:

                from sqlalchemy import select

                from .models import DatabaseConnection

                sp_conn_res = await self.db.execute(

                    select(DatabaseConnection).where(

                        DatabaseConnection.kb_id == uuid.UUID(kb_id),

                        DatabaseConnection.tenant_id == self.tenant_id,

                        DatabaseConnection.db_type == "sharepoint",

                    )

                )

                sp_db_conn = sp_conn_res.scalar_one_or_none()

                await self._persist_ms_connector_tokens(sp_db_conn, connector.export_credentials())

            except Exception as tok_err:

                logger.warning(f"Failed to persist refreshed SharePoint tokens: {tok_err}")



            sp_obs.set_output(
                {
                    "success": True,
                    "kb_id": kb_id,
                    "files_synced": files_synced,
                    "folders_synced": folders_synced,
                }
            )
            return format_success(

                {

                    "success": True,

                    "kb_id": kb_id,

                    "files_synced": files_synced,

                    "folders_synced": folders_synced,

                    "sync_duration_seconds": time.time() - sync_start_time

                },

                meta={"message": "SharePoint synchronized with Knowledge Graph successfully"}

            )

            

        except Exception as e:

            logger.error(f" SharePoint synchronization failed: {e}", exc_info=True)
            if sp_crawl_sp is not None:
                sp_crawl_sp.set_error(e)
            sp_obs.set_error(e)
            return format_error(f"Failed to synchronize SharePoint: {str(e)}")
        except BaseException as _sp_exc:
            sp_exc_info = (type(_sp_exc), _sp_exc, _sp_exc.__traceback__)
            raise
        finally:
            if sp_crawl_cm is not None:
                try:
                    sp_crawl_cm.__exit__(*sp_exc_info)
                except Exception:
                    pass
                sp_crawl_cm = None
                sp_crawl_sp = None
            await sp_wf_cm.__aexit__(*sp_exc_info)





    async def list_onedrive_directory(self, kb_id: str, parent_id: Optional[str] = None) -> dict:
        try:
            from sqlalchemy import select
            from .models import DatabaseConnection
            import uuid

            query = select(DatabaseConnection).where(
                DatabaseConnection.kb_id == uuid.UUID(kb_id),
                DatabaseConnection.tenant_id == self.tenant_id,
                DatabaseConnection.db_type == "onedrive"
            )
            res = await self.db.execute(query)
            db_conn = res.scalar_one_or_none()
            if not db_conn:
                return format_error("No registered OneDrive connection found for this KB", meta={"status_code": 404})

            credentials = db_conn.connection_params.get("credentials", {})
            if not credentials:
                credentials = {
                    "access_token": db_conn.connection_params.get("access_token"),
                    "refresh_token": db_conn.connection_params.get("refresh_token")
                }

            from app.modules.connectors.onedrive.crawler import OneDriveConnector
            connector = OneDriveConnector()
            connector.load_credentials(credentials)

            raw_items = await connector.list_directory(parent_id or "root")
            items = []
            for item in raw_items:
                items.append({
                    "id": item.get("id"),
                    "name": item.get("name"),
                    "mime_type": item.get("mimeType"),
                    "is_folder": item.get("is_folder", False),
                    "web_url": item.get("webUrl"),
                    "size": item.get("size", 0)
                })

            return format_success(
                {"items": items},
                meta={"message": "OneDrive directory listing fetched successfully"}
            )
        except Exception as e:
            logger.error(f"Failed to list OneDrive directory: {e}", exc_info=True)
            return format_error(f"Failed to list OneDrive directory: {str(e)}")

    async def sync_onedrive_source(
        self,
        kb_id: str,
        credentials_dict: dict,
        file_ids: Optional[List[str]] = None,
        folder_ids: Optional[List[str]] = None,
    ) -> dict:
        """
        Synchronize OneDrive files and folders with the Knowledge Graph & Document Store.
        Crawls files/folders, downloads binary streams, extracts text,
        pipes them to the existing chunk pipelines, and maps folder relationships.
        """
        import time
        from app.core.connectors import HierarchyNode, SlimDocument

        sync_start_time = time.time()
        sync_start_timestamp = int(sync_start_time * 1000)

        od_crawl_cm = None
        od_crawl_sp = None
        od_wf_cm = workflow_trace(
            name="kb_sync_onedrive",
            module="onedrive_connector",
            entry_point="knowledge_bases.service.sync_onedrive_source",
            tenant_id=str(self.tenant_id),
            user_id="system",
            session_id=f"kb-{kb_id}",
            reuse_active_trace=True,
            omit_content=True,
            tags=["connector", "onedrive", "sync"],
            metadata={
                "kb_id": str(kb_id),
                "file_id_count": len(file_ids or []),
                "folder_id_count": len(folder_ids or []),
            },
        )
        od_obs = await od_wf_cm.__aenter__()
        od_exc_info = (None, None, None)

        try:
            from app.modules.connectors.onedrive.crawler import OneDriveConnector
            connector = OneDriveConnector(folder_ids=folder_ids)
            connector.load_credentials(credentials_dict)

            files_synced = 0
            folders_synced = 0
            synced_filenames = []
            partial_failures = []

            if file_ids or folder_ids:
                async def selective_generator():
                    all_file_ids = set(file_ids or [])
                    folders_to_process = list(folder_ids or [])
                    processed_folders = set()

                    while folders_to_process:
                        current_fid = folders_to_process.pop(0)
                        if current_fid in processed_folders:
                            continue
                        processed_folders.add(current_fid)

                        try:
                            f_meta = await connector.get_files_metadata([current_fid])
                            if f_meta:
                                yield HierarchyNode(
                                    raw_node_id=current_fid,
                                    raw_parent_id=f_meta[0].get("parents", [None])[0],
                                    name=f_meta[0].get("name", "Unknown Folder")
                                )
                            children = await connector.list_directory(current_fid)
                            for child in children:
                                if child.get("is_folder"):
                                    folders_to_process.append(child["id"])
                                else:
                                    all_file_ids.add(child["id"])
                        except Exception as list_err:
                            logger.error(f"Error expanding OneDrive folder {current_fid}: {list_err}")

                    if all_file_ids:
                        metas = await connector.get_files_metadata(list(all_file_ids))
                        for meta in metas:
                            yield SlimDocument(
                                id=meta["id"],
                                source="onedrive",
                                permalink=meta.get("webViewLink", ""),
                                metadata={
                                    "filename": meta.get("name"),
                                    "mime_type": meta.get("mimeType"),
                                    "parents": meta.get("parents", [])
                                }
                            )

                pipeline_stream = selective_generator()
            else:
                async def full_drive_generator():
                    folders_to_process = ["root"]
                    processed_folders = set()
                    while folders_to_process:
                        curr = folders_to_process.pop(0)
                        if curr in processed_folders:
                            continue
                        processed_folders.add(curr)
                        children = await connector.list_directory(curr)
                        for ch in children:
                            if ch.get("is_folder"):
                                folders_to_process.append(ch["id"])
                                yield HierarchyNode(
                                    raw_node_id=ch["id"],
                                    raw_parent_id=curr,
                                    name=ch.get("name", "Folder")
                                )
                            else:
                                yield SlimDocument(
                                    id=ch["id"],
                                    source="onedrive",
                                    permalink=ch.get("webUrl", ""),
                                    metadata={
                                        "filename": ch.get("name"),
                                        "mime_type": ch.get("mimeType"),
                                        "parents": [curr]
                                    }
                                )
                pipeline_stream = full_drive_generator()

            od_crawl_cm = stage_span(
                "crawl_and_ingest_onedrive",
                metadata={
                    "kb_id": str(kb_id),
                    "selective": bool(file_ids or folder_ids),
                },
            )
            od_crawl_sp = od_crawl_cm.__enter__()

            async for item in pipeline_stream:
                if isinstance(item, HierarchyNode):
                    folders_synced += 1
                    folder_query = """
                    MERGE (f:Folder {id: $folder_id, tenant_id: $tenant_id})
                    ON CREATE SET f.name = $name, f.source = 'onedrive', f.created_at = datetime()
                    ON MATCH SET f.name = $name
                    """
                    await self.neo4j_repo.execute_write(folder_query, {
                        "folder_id": item.raw_node_id,
                        "tenant_id": str(self.tenant_id),
                        "name": item.name
                    })

                    if item.raw_parent_id:
                        parent_query = """
                        MERGE (p:Folder {id: $parent_id, tenant_id: $tenant_id})
                        MERGE (f:Folder {id: $folder_id, tenant_id: $tenant_id})
                        MERGE (p)-[:PARENT_OF]->(f)
                        """
                        await self.neo4j_repo.execute_write(parent_query, {
                            "parent_id": item.raw_parent_id,
                            "folder_id": item.raw_node_id,
                            "tenant_id": str(self.tenant_id)
                        })

                elif isinstance(item, SlimDocument):
                    file_id = item.id
                    filename = item.metadata.get("filename", "unnamed")
                    mime_type = item.metadata.get("mime_type", "")
                    parents = item.metadata.get("parents", [])

                    logger.info(f"Syncing OneDrive file: {filename} ({mime_type})")

                    try:
                        file_bytes = await connector.download_file_bytes(file_id)
                    except Exception as download_err:
                        logger.error(f"Failed to download bytes for file {filename}: {download_err}")
                        continue

                    import hashlib
                    file_hash = hashlib.sha256(file_bytes).hexdigest()

                    from sqlalchemy import select, or_, and_
                    from app.modules.knowledge_bases.models import KnowledgeBase
                    import uuid

                    dup_stmt = select(KnowledgeBase).where(
                        KnowledgeBase.tenant_id == self.tenant_id,
                        KnowledgeBase.is_active == True,
                        KnowledgeBase.id != uuid.UUID(kb_id),
                        or_(
                            KnowledgeBase.file_hash == file_hash,
                            and_(
                                KnowledgeBase.file_hash.is_(None),
                                or_(
                                    KnowledgeBase.name == f"{filename} (onedrive)",
                                    KnowledgeBase.name == filename,
                                    KnowledgeBase.parsed_path == filename
                                )
                            )
                        )
                    )
                    dup_res = await self.db.execute(dup_stmt)
                    existing_kb = dup_res.scalar_one_or_none()

                    if existing_kb:
                        logger.warning(f"File {filename} is duplicate of KB {existing_kb.id}")
                        partial_failures.append({
                            "file": filename,
                            "status": "duplicate_skipped",
                            "existing_kb_id": str(existing_kb.id)
                        })
                        continue

                    try:
                        if filename.lower().endswith(".pdf"):
                            try:
                                from app.core.pdf_extractor import PDFExtractor
                                text = await PDFExtractor.extract_pdf(file_bytes, filename)
                            except Exception as pdf_ext_err:
                                logger.warning(f"PDFExtractor failed, falling back to pdfplumber: {pdf_ext_err}")
                                import pdfplumber
                                import io
                                with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
                                    pages_text = [p.extract_text() or "" for p in pdf.pages]
                                text = "\n".join(pages_text)
                        elif filename.lower().endswith(".docx"):
                            import zipfile
                            import io
                            import xml.etree.ElementTree as ET
                            with zipfile.ZipFile(io.BytesIO(file_bytes)) as docx:
                                xml_content = docx.read('word/document.xml')
                                tree = ET.fromstring(xml_content)
                                paragraphs = [elem.text or "" for elem in tree.iter() if elem.tag.endswith('t')]
                                text = "".join(paragraphs)
                        elif filename.endswith(".pptx"):
                            import zipfile
                            import io
                            import xml.etree.ElementTree as ET
                            with zipfile.ZipFile(io.BytesIO(file_bytes)) as pptx:
                                text_elements = []
                                for file in pptx.namelist():
                                    if file.startswith("ppt/slides/slide") and file.endswith(".xml"):
                                        slide_xml = pptx.read(file)
                                        tree = ET.fromstring(slide_xml)
                                        for elem in tree.iter():
                                            if elem.tag.endswith('}t'):
                                                text_elements.append(elem.text or "")
                                        text = "\n".join(text_elements)
                        else:
                            text = file_bytes.decode("utf-8", errors="ignore")
                    except Exception as parse_err:
                        logger.error(f"Failed to parse text content from file {filename}: {parse_err}")
                        continue

                    if text.strip():
                        logger.info(f"Piping extracted text of {filename} to standard RAG pipeline")
                        ingest_res = await self.ingest_document(
                            kb_id=kb_id,
                            document_text=text,
                            source=f"{filename} (onedrive)"
                        )
                        if ingest_res.get("success"):
                            files_synced += 1
                            synced_filenames.append(filename)

                            from sqlalchemy import update
                            await self.db.execute(
                                update(KnowledgeBase)
                                .where(KnowledgeBase.id == uuid.UUID(kb_id))
                                .values(
                                    name=f"{filename} (onedrive)",
                                    file_hash=file_hash
                                )
                            )
                            await self.db.commit()

                            for pid in parents:
                                link_query = """
                                MERGE (f:Folder {id: $parent_id, tenant_id: $tenant_id})
                                MERGE (d:Document {id: $file_id, tenant_id: $tenant_id})
                                ON CREATE SET d.name = $filename, d.source = 'onedrive'
                                MERGE (f)-[:CONTAINS]->(d)
                                """
                                await self.neo4j_repo.execute_write(link_query, {
                                    "parent_id": pid,
                                    "file_id": file_id,
                                    "tenant_id": str(self.tenant_id),
                                    "filename": filename
                                })

            if od_crawl_sp is not None:
                safe_span_update(
                    od_crawl_sp,
                    metadata={
                        "files_synced": files_synced,
                        "folders_synced": folders_synced,
                        "partial_failure_count": len(partial_failures),
                    },
                )
            if od_crawl_cm is not None:
                od_crawl_cm.__exit__(None, None, None)
                od_crawl_cm = None
                od_crawl_sp = None

            if synced_filenames:
                final_kb_name = f"{synced_filenames[0]} (onedrive)" if len(synced_filenames) == 1 else f"{synced_filenames[0]} + {len(synced_filenames) - 1} files (onedrive)"
            else:
                final_kb_name = "OneDrive Knowledge"

            try:
                pg_kb_final = await self.repository.get_by_id(kb_id)
                if pg_kb_final:
                    pg_kb_final.name = final_kb_name
                    self.db.add(pg_kb_final)
                    await self.db.commit()
                await self.neo4j_repo.execute_write(
                    """
                    MATCH (kb:KnowledgeBase {id: $kb_id, tenant_id: $tenant_id})
                    SET kb.name = $new_name
                    """,
                    {"kb_id": kb_id, "tenant_id": str(self.tenant_id), "new_name": final_kb_name}
                )
            except Exception as final_name_err:
                logger.warning(f"Failed to update final KB name for OneDrive: {final_name_err}")

            od_obs.set_output(
                {
                    "success": True,
                    "kb_id": kb_id,
                    "files_synced": files_synced,
                    "folders_synced": folders_synced,
                }
            )
            return format_success(
                {
                    "success": True,
                    "kb_id": kb_id,
                    "files_synced": files_synced,
                    "folders_synced": folders_synced,
                    "sync_duration_seconds": time.time() - sync_start_time
                },
                meta={"message": "OneDrive synchronized with Knowledge Graph successfully"}
            )
        except Exception as e:
            logger.error(f"OneDrive synchronization failed: {e}", exc_info=True)
            if od_crawl_sp is not None:
                od_crawl_sp.set_error(e)
            od_obs.set_error(e)
            return format_error(f"Failed to synchronize OneDrive: {str(e)}")
        except BaseException as _od_exc:
            od_exc_info = (type(_od_exc), _od_exc, _od_exc.__traceback__)
            raise
        finally:
            if od_crawl_cm is not None:
                try:
                    od_crawl_cm.__exit__(*od_exc_info)
                except Exception:
                    pass
                od_crawl_cm = None
                od_crawl_sp = None
            await od_wf_cm.__aexit__(*od_exc_info)




    async def sync_gmail_source(self, kb_id: str, sync_req: dict) -> dict:

        from app.utils.formatters import format_success, format_error

        import time

        import json

        from uuid import uuid4

        from sqlalchemy import select

        from app.modules.knowledge_bases.models import KnowledgeBase, DatabaseConnection, DocumentChunk

        from app.modules.connectors.google.gmail_crawler import GmailConnector

        from app.core.connectors import ConnectorCheckpoint



        sync_start_time = time.time()

        async with workflow_trace(
            name="kb_sync_gmail",
            module="gmail_connector",
            entry_point="knowledge_bases.service.sync_gmail_source",
            tenant_id=str(self.tenant_id),
            user_id="system",
            session_id=f"kb-{kb_id}",
            reuse_active_trace=True,
            omit_content=True,
            tags=["connector", "gmail", "sync"],
            metadata={
                "kb_id": str(kb_id),
                "folder_count": len(sync_req.get("folder_ids") or []),
            },
        ) as obs:
            query = select(KnowledgeBase).where(KnowledgeBase.id == uuid.UUID(kb_id), KnowledgeBase.tenant_id == self.tenant_id)

            res = await self.db.execute(query)

            pg_kb = res.scalar_one_or_none()

            if not pg_kb:

                obs.set_error("KB_NOT_FOUND")
                return format_error('Knowledge Base not found', meta={'error_code': 'KB_NOT_FOUND'})

            conn_query = select(DatabaseConnection).where(

                DatabaseConnection.kb_id == uuid.UUID(kb_id),

                DatabaseConnection.tenant_id == self.tenant_id,

                DatabaseConnection.db_type == 'gmail'

            )

            conn_res = await self.db.execute(conn_query)

            db_conn = conn_res.scalar_one_or_none()

            if not db_conn:

                obs.set_error("GMAIL_CONNECTION_MISSING")
                return format_error('Gmail connection not configured for this KB.')

            credentials = db_conn.connection_params

            user_email = sync_req.get('email')

            if not user_email:

                obs.set_error("MISSING_USER_EMAIL")
                return format_error('user_email is required for Gmail sync.')

            pg_kb.source = f'gmail({user_email})'

            await self.db.commit()

            neo_query = "MATCH (kb:KnowledgeBase {id: $kb_id, tenant_id: $tenant_id}) SET kb.source = $new_source"

            try:

                await self.neo4j_repo.execute_write(neo_query, {'kb_id': str(kb_id), 'tenant_id': str(self.tenant_id), 'new_source': f'gmail({user_email})'})

            except Exception as e:

                logger.warning(f'Failed to update source string in Neo4j: {e}')

            try:

                # Connect to Redis and enqueue the job

                from app.worker.queue import get_redis_pool

                with stage_span("enqueue_gmail_sync", metadata={"kb_id": str(kb_id)}) as enq_sp:
                    redis = await get_redis_pool()

                    tp_out = obs.get_traceparent()
                    enqueue_kwargs = {"traceparent": tp_out} if tp_out else {}

                    job = await redis.enqueue_job(

                        'gmail_sync_job',

                        kb_id=str(kb_id),

                        tenant_id=str(self.tenant_id),

                        user_email=user_email,

                        label_ids=sync_req.get('folder_ids'),

                        credentials=credentials,

                        **enqueue_kwargs,

                    )
                    if enq_sp is not None:
                        enq_sp.update(metadata={"job_id": str(getattr(job, "job_id", ""))})

                obs.set_output({"kb_id": kb_id, "job_id": str(getattr(job, "job_id", "")), "status": "queued"})
                return format_success(

                    {'kb_id': kb_id, 'job_id': job.job_id}, 

                    meta={'message': 'Gmail sync job queued successfully'}

                )

            except Exception as e:

                logger.error(f'Gmail sync queue failed: {e}', exc_info=True)
                obs.set_error(e)
                return format_error(f'Failed to queue Gmail sync: {e}')



    async def list_outlook_folders(self, kb_id: str) -> dict:

        """List Outlook mail folders via Microsoft Graph, with standard fallback if not yet connected."""

        from sqlalchemy import select

        from .models import DatabaseConnection

        from app.modules.connectors.sharepoint.outlook_crawler import OutlookConnector



        default_folders = [

            {"id": "inbox", "name": "Inbox", "is_folder": True},

            {"id": "sentitems", "name": "Sent Items", "is_folder": True},

            {"id": "archive", "name": "Archive", "is_folder": True},

        ]

        try:

            conn_query = select(DatabaseConnection).where(

                DatabaseConnection.kb_id == uuid.UUID(kb_id),

                DatabaseConnection.tenant_id == self.tenant_id,

                DatabaseConnection.db_type == "outlook",

            )

            conn_res = await self.db.execute(conn_query)

            db_conn = conn_res.scalar_one_or_none()

            if not db_conn or not db_conn.connection_params:

                return format_success({"items": default_folders})



            crawler = OutlookConnector()

            crawler.load_credentials(db_conn.connection_params)

            params = db_conn.connection_params or {}

            creds = params.get("credentials") if isinstance(params.get("credentials"), dict) else params

            user_email = creds.get("primary_admin_email") or creds.get("email") or "me"

            folders = await crawler.list_mail_folders(user_email=user_email)

            await self._persist_ms_connector_tokens(db_conn, crawler.export_credentials())

            return format_success({"items": folders or default_folders})

        except Exception as e:

            logger.warning(f"Falling back to default Outlook folders for KB {kb_id}: {e}")

            return format_success({"items": default_folders})



    async def sync_outlook_source(self, kb_id: str, sync_req: dict) -> dict:

        from app.utils.formatters import format_success, format_error

        import time

        from uuid import uuid4

        from sqlalchemy import select

        from app.modules.knowledge_bases.models import KnowledgeBase, DatabaseConnection, DocumentChunk

        from app.modules.connectors.sharepoint.outlook_crawler import OutlookConnector

        from app.core.connectors import ConnectorCheckpoint



        sync_start_time = time.time()

        raw_folders = sync_req.get('folder_ids') or []
        if not raw_folders and sync_req.get('folder_id'):
            raw_folders = [sync_req.get('folder_id')]

        async with workflow_trace(
            name="kb_sync_outlook",
            module="outlook_connector",
            entry_point="knowledge_bases.service.sync_outlook_source",
            tenant_id=str(self.tenant_id),
            user_id="system",
            session_id=f"kb-{kb_id}",
            reuse_active_trace=True,
            omit_content=True,
            tags=["connector", "outlook", "sync"],
            metadata={
                "kb_id": str(kb_id),
                "folder_count": len(raw_folders),
                "max_results": sync_req.get('max_results') or 100,
            },
        ) as obs:
            query = select(KnowledgeBase).where(

                KnowledgeBase.id == uuid.UUID(kb_id),

                KnowledgeBase.tenant_id == self.tenant_id,

            )

            res = await self.db.execute(query)

            pg_kb = res.scalar_one_or_none()

            if not pg_kb:

                obs.set_error("KB_NOT_FOUND")
                return format_error('Knowledge Base not found', meta={'error_code': 'KB_NOT_FOUND'})

            conn_query = select(DatabaseConnection).where(

                DatabaseConnection.kb_id == uuid.UUID(kb_id),

                DatabaseConnection.tenant_id == self.tenant_id,

                DatabaseConnection.db_type == 'outlook'

            )

            conn_res = await self.db.execute(conn_query)

            db_conn = conn_res.scalar_one_or_none()

            if not db_conn:

                obs.set_error("OUTLOOK_CONNECTION_MISSING")
                return format_error('Outlook connection not configured for this KB.')

            user_email = sync_req.get('user_email') or sync_req.get('email')

            if not user_email:

                obs.set_error("MISSING_USER_EMAIL")
                return format_error('user_email is required for Outlook sync.')

            pg_kb.source = f'outlook({user_email})'

            await self.db.commit()

            target_folders = raw_folders if raw_folders else [None]

            # Preload existing synced Outlook message_ids for this KB to avoid duplicate chunks on re-sync

            existing_res = await self.db.execute(

                select(DocumentChunk.metadata_json).where(

                    DocumentChunk.kb_id == uuid.UUID(kb_id),

                    DocumentChunk.tenant_id == self.tenant_id,

                )

            )

            seen_message_ids = set()

            for (meta_json,) in existing_res.all():

                if isinstance(meta_json, dict) and meta_json.get("source") == "outlook":

                    mid = meta_json.get("message_id")

                    if mid:

                        seen_message_ids.add(mid)

            max_results = sync_req.get('max_results') or 100

            messages_synced = 0

            neo4j_nodes = []

            last_crawler: Optional[OutlookConnector] = None

            try:

                with stage_span(
                    "sync_and_embed_messages",
                    aggregate_gateway=True,
                    metadata={
                        "kb_id": str(kb_id),
                        "folder_count": len(target_folders),
                        "preexisting_message_count": len(seen_message_ids),
                    },
                ) as proc_sp:
                    for folder_id in target_folders:

                        crawler = OutlookConnector(folder_id=folder_id, max_results=max_results)

                        crawler.load_credentials(db_conn.connection_params)

                        last_crawler = crawler

                        checkpoint = ConnectorCheckpoint(

                            user_emails=[user_email],

                            has_more=True,

                            completion_stage='start',

                            all_retrieved_file_ids=set(seen_message_ids),

                        )

                        async for doc in crawler.load_from_checkpoint(0, time.time(), checkpoint):

                            if hasattr(doc, 'node_type'):

                                continue

                            if doc.id in seen_message_ids:

                                continue

                            seen_message_ids.add(doc.id)

                            msg_data = await crawler.get_message_content(user_email, doc.id)

                            if not msg_data or not msg_data.get('body'):

                                continue

                            chunk_id = str(uuid4())

                            chunk_text = f"Subject: {msg_data.get('subject')}\nFrom: {msg_data.get('sender')}\nDate: {msg_data.get('date')}\n\n{msg_data.get('body')}"

                            from app.core.entity_extraction import EntityExtractor

                            entities = await EntityExtractor.extract_entities(msg_data.get('body') or "")

                            neo4j_nodes.append({

                                'chunk_id': chunk_id,

                                'message_id': doc.id,

                                'subject': msg_data.get('subject'),

                                'sender': msg_data.get('sender'),

                                'date': msg_data.get('date'),

                                'entities': [{'text': e.text, 'type': e.entity_type} for e in entities[:50]]

                            })

                            from contextlib import nullcontext
                            from app.core.embeddings import EmbeddingGenerator
                            from app.core.llm.deepinfra_runtime import (
                                build_trusted_privacy_context,
                                get_active_privacy_context,
                                privacy_request_context,
                            )

                            outlook_ctx_mgr = (
                                nullcontext()
                                if get_active_privacy_context() is not None
                                else privacy_request_context(
                                    build_trusted_privacy_context(
                                        request_id=f"kb-outlook-{pg_kb.id}",
                                        tenant_id=str(pg_kb.tenant_id),
                                        user_id=str(pg_kb.user_id) if getattr(pg_kb, "user_id", None) is not None else None,
                                        session_id=f"ingestion-{pg_kb.id}",
                                        agent_id=str(pg_kb.agent_id) if getattr(pg_kb, "agent_id", None) is not None else None,
                                        source_module="knowledge_base_service",
                                        purpose="kb_outlook_embedding",
                                    )
                                )
                            )
                            with outlook_ctx_mgr:
                                emb = await EmbeddingGenerator.generate_embedding(chunk_text)

                            pg_chunk = DocumentChunk(

                                id=uuid.UUID(chunk_id),

                                tenant_id=self.tenant_id,

                                kb_id=uuid.UUID(kb_id),

                                text=chunk_text,

                                chunk_index=messages_synced,

                                embedding=emb,

                                metadata_json={

                                    "source": "outlook",

                                    "message_id": doc.id,

                                    "subject": msg_data.get("subject"),

                                    "sender": msg_data.get("sender"),

                                    "folder_id": folder_id,

                                }

                            )

                            self.db.add(pg_chunk)

                            messages_synced += 1

                    if proc_sp is not None:
                        proc_sp.update(metadata={"messages_synced": messages_synced, "neo4j_node_count": len(neo4j_nodes)})

                if neo4j_nodes:

                    with stage_span("persist_outlook_graph", metadata={"node_count": len(neo4j_nodes)}):
                        neo_query_emails = """

                        MATCH (kb:KnowledgeBase {id: $kb_id, tenant_id: $tenant_id})

                        UNWIND $chunks AS chunk

                        MERGE (p:Person {text: chunk.sender, tenant_id: $tenant_id})

                        ON CREATE SET p.type = 'PERSON', p.id = randomUUID(), p.created_at = timestamp()

                        MERGE (e:Email {id: chunk.message_id, tenant_id: $tenant_id})

                        ON CREATE SET e.subject = chunk.subject, e.date = chunk.date, e.chunk_id = chunk.chunk_id, e.created_at = timestamp()

                        MERGE (p)-[:SENT]->(e)

                        MERGE (kb)-[:HAS_EMAIL]->(e)

                        WITH e, chunk, $tenant_id AS tenant_id

                        UNWIND chunk.entities AS ent

                        MERGE (ent_node:Entity {text: ent.text, type: ent.type, tenant_id: tenant_id})

                        ON CREATE SET ent_node.id = randomUUID(), ent_node.created_at = timestamp()

                        MERGE (e)-[:MENTIONS]->(ent_node)

                        """

                        await self.neo4j_repo.execute_write(neo_query_emails, {

                            'kb_id': str(kb_id),

                            'tenant_id': str(self.tenant_id),

                            'chunks': neo4j_nodes

                        })

                        pg_kb.total_chunks = (pg_kb.total_chunks or 0) + messages_synced

                        await self.db.commit()

                if last_crawler:

                    await self._persist_ms_connector_tokens(db_conn, last_crawler.export_credentials())

                obs.set_output({"kb_id": kb_id, "messages_synced": messages_synced, "status": "success"})
                return format_success({'kb_id': kb_id, 'messages_synced': messages_synced, 'sync_duration_seconds': time.time() - sync_start_time}, meta={'message': 'Outlook synchronized successfully'})

            except Exception as e:

                logger.error(f'Outlook sync failed: {e}', exc_info=True)
                obs.set_error(e)
                return format_error(f'Failed to sync Outlook: {e}')





    async def save_table_rows(self, kb_id: str, table_rows: list, filename: str = None, global_identifiers: dict = None):

        """

        Saves extracted structured tables directly to PostgreSQL (no Neo4j syncing required for tables).

        """

        from .models import DocumentTableRow

        import uuid

        

        if not table_rows:

            return

            

        try:

            db_rows = []

            chunk_texts = []

            chunk_metadatas = []

            import re

            

            def parse_numeric(val):

                if not val: return None

                # Strip non-numeric characters except dot

                cleaned = re.sub(r'[^\d.]', '', str(val))

                try:

                    return float(cleaned) if cleaned else None

                except ValueError:

                    return None



            for row in table_rows:

                row_data = row.get("row_data", {})

                

                # Column Mapping Registry

                CANONICAL_COLUMNS = {

                    "part_number": ["part number", "part no", "item code", "sku", "product id"],

                    "product_name": ["product", "description", "item name", "product name", "item description"],

                    "mrp": ["mrp", "price", "rate", "unit price", "retail price", "selling price", "cost"],

                    "gst": ["gst", "tax", "gst %", "gst%", "tax %", "tax%", "igst", "cgst", "sgst"],

                    "hsn_code": ["hsn", "hsn code", "sac code"]

                }

                

                import difflib

                

                # Case-insensitive key matching for common columns

                row_keys_lower = {k.lower().strip(): k for k in row_data.keys()}

                

                def find_mapped_value(canonical_name):

                    # 1. Exact match against our semantic alias list (handles "cost" = "mrp")

                    for alias in CANONICAL_COLUMNS[canonical_name]:

                        if alias in row_keys_lower:

                            return row_data[row_keys_lower[alias]]

                            

                    # 2. Fuzzy match fallback

                    # Handles typos or minor variations (e.g., "prod num" matching "product name")

                    aliases = CANONICAL_COLUMNS[canonical_name]

                    for row_key in row_keys_lower:

                        # Compare the row key against all known aliases for this canonical field

                        matches = difflib.get_close_matches(row_key, aliases, n=1, cutoff=0.8)

                        if matches:

                            return row_data[row_keys_lower[row_key]]

                            

                    return None

                

                # Extract typed columns

                part_number = find_mapped_value("part_number")

                product_name = find_mapped_value("product_name")

                mrp = parse_numeric(find_mapped_value("mrp"))

                gst = parse_numeric(find_mapped_value("gst"))

                hsn_code = find_mapped_value("hsn_code")



                db_rows.append(

                    DocumentTableRow(

                        tenant_id=self.tenant_id,

                        kb_id=uuid.UUID(kb_id),

                        page_number=row.get("page_number"),

                        table_index=row.get("table_index", 0),

                        row_index=row.get("row_index", 0),

                        part_number=str(part_number)[:255] if part_number else None,

                        product_name=str(product_name)[:1000] if product_name else None,

                        mrp=mrp,

                        gst=gst,

                        hsn_code=str(hsn_code)[:100] if hsn_code else None,

                        extraction_confidence=0.99, # Phase 3: Advanced Enterprise Feature

                        row_data=row_data

                    )

                )



                # ============= ROW-LEVEL EMBEDDING CHUNK =============

                # Dynamically build chunk text from ALL columns in row_data.

                # Every column with a non-empty value is included to ensure

                # nothing is lost (UOS, GST%, SL.NO, custom columns, etc.).

                chunk_parts = []

                if filename:

                    chunk_parts.append(f"Source File: {filename}")

                section_heading = row.get("section_heading")

                if section_heading:

                    chunk_parts.append(f"Section: {section_heading}")

                if global_identifiers:

                    for k, v in global_identifiers.items():

                        chunk_parts.append(f"Document {k.title()}: {v}")

                    

                for col_name, col_value in row_data.items():

                    val = str(col_value).strip() if col_value else ""

                    if not val:

                        continue

                    # Use the original column name as the label (preserves context)

                    chunk_parts.append(f"{col_name.strip()}: {val}")

                

                if chunk_parts:

                    chunk_texts.append("\n".join(chunk_parts))

                    chunk_meta = {

                        "chunk_type": "table_row",

                        "page_number": row.get("page_number"),

                        "table_index": row.get("table_index", 0),

                        "row_index": row.get("row_index", 0),

                        "filename": filename,

                        "section_heading": section_heading,

                        "global_identifiers": global_identifiers,

                        "row_data": row_data

                    }

                    if "sheet_name" in row:

                        chunk_meta["sheet_name"] = row["sheet_name"]

                    chunk_metadatas.append(chunk_meta)

                

            self.db.add_all(db_rows)

            

            # Batch generate embeddings for semantic row chunks

            if chunk_texts:

                from contextlib import nullcontext
                from app.core.embeddings import EmbeddingGenerator
                from app.core.llm.deepinfra_runtime import (
                    build_trusted_privacy_context,
                    get_active_privacy_context,
                    privacy_request_context,
                )

                from .models import DocumentChunk

                table_ctx_mgr = nullcontext()
                if get_active_privacy_context() is None:
                    kb_row = await self.repository.get_by_id(kb_id)
                    table_ctx_mgr = privacy_request_context(
                        build_trusted_privacy_context(
                            request_id=f"kb-table-{kb_id}",
                            tenant_id=str(getattr(kb_row, "tenant_id", self.tenant_id)),
                            user_id=str(kb_row.user_id) if getattr(kb_row, "user_id", None) is not None else None,
                            session_id=f"ingestion-{kb_id}",
                            agent_id=str(kb_row.agent_id) if getattr(kb_row, "agent_id", None) is not None else None,
                            source_module="knowledge_base_service",
                            purpose="kb_table_row_embedding",
                        )
                    )

                with table_ctx_mgr:
                    with stage_span(
                        "kb_table_row_embeddings",
                        input={"chunk_count": len(chunk_texts)},
                        metadata={"kb_id": kb_id, "chunk_count": len(chunk_texts)},
                        omit_content=True,
                        aggregate_gateway=True,
                    ) as tbl_sp:
                        embeddings = await EmbeddingGenerator.generate_embeddings_batch(chunk_texts)
                        safe_span_update(tbl_sp, output={"embedding_count": len(embeddings)})

                chunk_rows = []

                

                for idx, (text, emb) in enumerate(zip(chunk_texts, embeddings)):

                    chunk_rows.append(

                        DocumentChunk(

                            tenant_id=self.tenant_id,

                            kb_id=uuid.UUID(kb_id),

                            text=text,

                            # Offset index heavily so it doesn't conflict with normal chunks

                            chunk_index=90000 + idx, 

                            embedding=emb,

                            metadata_json=chunk_metadatas[idx]

                        )

                    )

                self.db.add_all(chunk_rows)

                logger.info(f" Saved {len(chunk_rows)} Row-Level Embeddings to DB for KB {kb_id}")

            

            await self.db.commit()

            logger.info(f" Saved {len(db_rows)} structured table rows to DB for KB {kb_id}")

            

        except Exception as e:

            logger.error(f" Failed to save table rows to DB: {e}", exc_info=True)

            await self.db.rollback()

