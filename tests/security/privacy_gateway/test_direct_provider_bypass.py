"""Phase 7 Static AST Security Gate: Zero Direct AI Provider Egress Bypass in `app/`."""

from __future__ import annotations

import ast
from pathlib import Path

from app.core.llm.gateway.provenance import PROVENANCE_PRODUCTION_READY
from app.modules.privacy_gateway.provenance import RECEIPT_PROVENANCE_PRODUCTION_READY

APP_ROOT = Path("app")

# Only core gateway internals may import underlying third-party SDKs or raw DeepInfra URLs.
SDK_ALLOWED_PREFIXES = (
    "app/core/llm/gateway/",
    "app/core/llm/deepinfra_adapter.py",
)

RAW_URL_ALLOWED_FILES = (
    "app/core/config.py",
    "app/core/llm/deepinfra_adapter.py",
    "app/core/llm/gateway/",
)

# Config-default base_url constants passed into ProviderTargetConfig (zero raw HTTP imports allowed)
BASE_URL_CONFIG_ONLY_FILES = (
    "app/core/embeddings.py",
    "app/core/llm/deepinfra.py",
    "app/core/multi_llm/providers/deepinfra_provider.py",
)


def _is_allowed(rel: str, allow_list: tuple[str, ...]) -> bool:
    return any(rel == entry or rel.startswith(entry) for entry in allow_list)


def test_provenance_production_flags_enabled():
    assert PROVENANCE_PRODUCTION_READY is True
    assert RECEIPT_PROVENANCE_PRODUCTION_READY is True


def test_zero_direct_openai_or_langchain_sdk_bypasses_in_app():
    offenders: list[str] = []
    for py_file in sorted(APP_ROOT.rglob("*.py")):
        rel = py_file.as_posix()
        if _is_allowed(rel, SDK_ALLOWED_PREFIXES):
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in ("openai", "langchain_openai"):
                        offenders.append(f"{rel}:{node.lineno} import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod.startswith("openai") or mod.startswith("langchain_openai"):
                    if any(a.name in ("OpenAI", "AsyncOpenAI", "ChatOpenAI") for a in node.names):
                        offenders.append(f"{rel}:{node.lineno} from {mod} import ...")
    assert offenders == [], f"Direct AI SDK bypasses detected: {offenders}"


def test_zero_direct_provider_urls_or_provenance_leaks_in_app():
    url_offenders: list[str] = []
    prov_offenders: list[str] = []
    for py_file in sorted(APP_ROOT.rglob("*.py")):
        rel = py_file.as_posix()
        src = py_file.read_text(encoding="utf-8")

        if not _is_allowed(rel, RAW_URL_ALLOWED_FILES):
            if "api.deepinfra.com" in src or "api.openai.com" in src:
                if _is_allowed(rel, BASE_URL_CONFIG_ONLY_FILES):
                    tree_http = ast.parse(src)
                    for node in ast.walk(tree_http):
                        if isinstance(node, ast.Import) and any(
                            a.name in ("httpx", "requests", "aiohttp", "openai") for a in node.names
                        ):
                            url_offenders.append(f"{rel} imports direct HTTP/SDK alongside URL")
                        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] in (
                            "httpx",
                            "requests",
                            "aiohttp",
                            "openai",
                        ):
                            url_offenders.append(f"{rel} imports direct HTTP/SDK alongside URL")
                else:
                    url_offenders.append(rel)

        if rel not in (
            "app/modules/privacy_gateway/provenance.py",
            "app/core/llm/gateway/egress.py",
        ):
            tree = ast.parse(src)
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    if "privacy_gateway.provenance" in mod or any(
                        a.name in ("_InternalProviderOutputReceiptIssuer", "ProviderOutputReceiptIssuer")
                        for a in node.names
                    ):
                        prov_offenders.append(rel)

    assert url_offenders == [], f"Direct provider URL references outside adapter/config: {url_offenders}"
    assert prov_offenders == [], f"Provenance issuer leaked outside egress boundary: {prov_offenders}"
