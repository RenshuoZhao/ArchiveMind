"""Same-origin business workbench. Browser never receives the shared Agent API secret."""
from pathlib import Path
import re
import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from agents.workflow_tools import workflow_base_url

STATIC = Path(__file__).resolve().parents[1] / "workbench"
router = APIRouter(prefix="/workbench")
UPLOAD_PATH = "material-tasks/upload"


def body_limit(path: str) -> int:
    """Only the documented upload path carries a file; every other call keeps the tight cap."""
    return 3_000_000 if path == UPLOAD_PATH else 100_000


@router.get("/capabilities")
async def capabilities():
    """Public code capability handshake; no account, model or environment information."""
    return {"api_version": 3, "features": ["operations", "prompt_catalog", "material_workflow",
                                            "context_snapshots", "procedural_memory", "local_otel_traces",
                                            "streaming_query", "sandboxed_pdf_extract"]}


@router.post("/agent/parse-pdf")
async def agent_parse_pdf(request: Request):
    """Sandboxed PDF-to-text preprocessor for authenticated HR/ADMIN material uploads."""
    from enterprise_agents.pdf_extract import MAX_PDF_BYTES, parse_pdf_sandboxed
    from enterprise_agents.store import LedgerError
    from service.service import _verify_workflow_session

    _, _, role, _ = await _verify_workflow_session(request)
    if role not in ("ADMIN", "HR"):
        raise HTTPException(status_code=403, detail="当前账户无权上传或解析材料。")
    raw = await request.body()
    if len(raw) > MAX_PDF_BYTES:
        raise HTTPException(status_code=413, detail="PDF 文件不能超过 2 MB。")
    try:
        return parse_pdf_sandboxed(raw)
    except LedgerError as exc:
        messages = {
            "PDF_MAGIC_INVALID": "文件不是有效的 PDF 格式。",
            "PDF_TOO_MANY_PAGES": "PDF 页数超过上限（最多 20 页）。",
            "PDF_TEXT_TOO_LONG": "PDF 提取文本超过 10,000 字上限。",
            "PDF_NO_EXTRACTABLE_TEXT": "PDF 未包含可提取文本（且未启用 OCR 适配器）。",
            "PDF_OCR_FAILED": "PDF 扫描件 OCR 解析失败，请改用纯文本材料或人工录入。",
            "PDF_PARSE_TIMEOUT": "PDF 解析超时，请检查文件是否损坏。",
            "SENSITIVE_CONTENT_REJECTED": "PDF 中包含疑似凭据或密钥，已拦截。",
        }
        raise HTTPException(status_code=exc.status, detail=messages.get(exc.code, "PDF 安全解析失败。")) from None


@router.get("")
@router.get("/")
async def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control":"no-store",
        "X-Content-Type-Options":"nosniff", "Referrer-Policy":"same-origin",
        "Content-Security-Policy":"default-src 'self'; script-src 'self'; style-src 'self'; font-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"})


@router.api_route("/business/{path:path}", methods=["GET","POST","PUT","DELETE"])
async def business_proxy(path: str, request: Request):
    # Only business API paths, fixed backend URL, no redirects, no client-controlled upstream.
    if not re.fullmatch(r"[A-Za-z0-9._/-]+",path) or ".." in path.split("/"):
        raise HTTPException(status_code=400,detail="Invalid business path")
    raw = await request.body()
    if len(raw)>body_limit(path): raise HTTPException(status_code=413,detail="Request too large")
    headers={}
    for name in ("content-type","x-csrf-token","x-xsrf-token"):
        if name in request.headers: headers[name]=request.headers[name]
    session=request.cookies.get("JSESSIONID","")
    if session:
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,256}",session): raise HTTPException(status_code=401)
        headers["cookie"]="JSESSIONID="+session
    try:
        async with httpx.AsyncClient(base_url=workflow_base_url(),trust_env=False,follow_redirects=False,timeout=20) as client:
            upstream=await client.request(request.method,"/api/"+path,params=request.query_params,content=raw,headers=headers)
        response=Response(upstream.content,status_code=upstream.status_code,
            headers={"Content-Type":upstream.headers.get("content-type","application/json"),"Cache-Control":"no-store",
                     "X-Content-Type-Options":"nosniff"})
        for cookie in upstream.headers.get_list("set-cookie"):
            if cookie.startswith("JSESSIONID="): response.headers.append("set-cookie",cookie)
        return response
    except (httpx.HTTPError,ValueError):
        raise HTTPException(status_code=503,detail="业务服务暂不可用，请检查后端服务后重试。")


@router.post("/agent/{operation}")
async def agent_operation(operation: str, payload: dict, request: Request):
    # Business-only entry, deliberately independent of generic bearer endpoints.
    # Each delegated handler verifies real backend login + CSRF and tools reauthorize access.
    from service.service import (MaterialExtractInput, WorkflowConversationInput, material_extract, workflow_conversation, workflow_conversation_stream)
    try:
        if operation=="conversation":
            return await workflow_conversation(WorkflowConversationInput.model_validate(payload),request)
        if operation=="conversation-stream":
            return await workflow_conversation_stream(WorkflowConversationInput.model_validate(payload),request)
        if operation=="material-extract":
            return await material_extract(MaterialExtractInput.model_validate(payload),request)
    except ValueError:
        raise HTTPException(status_code=422,detail="请求字段不正确。")
    raise HTTPException(status_code=404)


class _RevalidatedStatic(StaticFiles):
    """Serve workbench assets with revalidation instead of heuristic caching.

    Without an explicit Cache-Control, browsers keep an old workbench.js after a fix and the
    page then looks broken in ways the server cannot reproduce — a duplicated navigation was
    traced to exactly this. `no-cache` still allows the file to be stored but forces a
    conditional request, so an unchanged asset costs a 304 and a changed one is picked up at
    once. It is not `no-store`: that would re-download 63 KB on every navigation.
    """

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers['Cache-Control'] = 'no-cache'
        return response


def mount_workbench(app):
    from service.enterprise import mount_enterprise
    mount_enterprise(app)
    app.include_router(router)
    app.mount("/workbench/assets",_RevalidatedStatic(directory=STATIC),name="workbench-assets")
