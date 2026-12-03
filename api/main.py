from fastapi import FastAPI, UploadFile, File, HTTPException, Form, Request, Depends
from fastapi.responses import JSONResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
import shutil
import os
import time
import uuid
import json
import subprocess
import urllib.request
from contextlib import asynccontextmanager
from pipeline_runner import executar_pipeline
from core.cutter import get_video_metadata

# Configuração de logging estruturado (JSON)
import structlog

structlog.configure(
    processors=[
        structlog.stdlib.filter_by_level,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.stdlib.PositionalArgumentsFormatter(),
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        structlog.processors.UnicodeDecoder(),
        structlog.processors.JSONRenderer()
    ],
    context_class=dict,
    logger_factory=structlog.stdlib.LoggerFactory(),
    wrapper_class=structlog.stdlib.BoundLogger,
    cache_logger_on_first_use=True,
)

logger = structlog.get_logger()

# Configurações de segurança
INTERNAL_SERVICE_TOKEN = os.getenv("INTERNAL_SERVICE_TOKEN")
MAX_UPLOAD_SIZE = 2 * 1024 * 1024 * 1024  # 2GB
ALLOWED_VIDEO_TYPES = {"video/mp4", "video/x-matroska", "video/quicktime", "video/x-msvideo", "video/mxf"}

security = HTTPBearer(auto_error=False)


async def verify_token(request: Request, credentials: HTTPAuthorizationCredentials = Depends(security)):
    """
    Middleware de autenticação service-to-service.
    Se INTERNAL_SERVICE_TOKEN não estiver definido, roda sem auth (modo dev/teste).
    """
    if not INTERNAL_SERVICE_TOKEN:
        return  # Modo desenvolvimento: sem autenticação

    # Health check não requer autenticação
    if request.url.path == "/health":
        return

    if not credentials or credentials.scheme.lower() != "bearer":
        logger.warning("auth_missing", path=request.url.path, client=request.client.host)
        raise HTTPException(status_code=401, detail="Token de autenticação obrigatório")

    if credentials.credentials != INTERNAL_SERVICE_TOKEN:
        logger.warning("auth_invalid", path=request.url.path, client=request.client.host)
        raise HTTPException(status_code=403, detail="Token inválido")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup
    logger.info("service_starting", version="1.3", service="CORTEX")
    yield
    # Shutdown
    logger.info("service_stopping", service="CORTEX")


app = FastAPI(
    title="CORTEX API",
    version="1.3",
    lifespan=lifespan,
    dependencies=[Depends(verify_token)]
)

# Pasta dedicada para arquivos gerados (segurança: não expõe código fonte)
OUTPUT_DIR = os.getenv("OUTPUT_DIR", "/app/output")
os.makedirs(OUTPUT_DIR, exist_ok=True)
app.mount("/output", StaticFiles(directory=OUTPUT_DIR), name="output")


@app.middleware("http")
async def log_requests(request: Request, call_next):
    """Middleware para logging estruturado de requisições com correlation ID."""
    correlation_id = request.headers.get("X-Correlation-ID", str(uuid.uuid4())[:8])
    start_time = time.time()

    structlog.contextvars.bind_contextvars(correlation_id=correlation_id)

    logger.info("request_start", method=request.method, path=request.url.path, client=request.client.host)

    try:
        response = await call_next(request)
    except Exception as e:
        duration_ms = int((time.time() - start_time) * 1000)
        logger.error("request_error", method=request.method, path=request.url.path, duration_ms=duration_ms, error=str(e))
        raise

    duration_ms = int((time.time() - start_time) * 1000)
    logger.info("request_end", method=request.method, path=request.url.path, status_code=response.status_code, duration_ms=duration_ms)

    response.headers["X-Correlation-ID"] = correlation_id
    return response


@app.get("/")
def read_root():
    # Serve o frontend de teste
    return FileResponse("frontend_teste.html")


def check_ffmpeg() -> bool:
    """Verifica se FFmpeg está instalado e funcional."""
    try:
        subprocess.run(
            ["ffmpeg", "-version"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=5
        )
        return True
    except Exception:
        return False


def check_ollama() -> bool:
    """Verifica se Ollama está respondendo na rede infra-stack."""
    try:
        urllib.request.urlopen("http://ai-ollama:11434/api/tags", timeout=5)
        return True
    except Exception:
        return False


@app.get("/health")
def health_check():
    """
    Healthcheck estendido para Docker e monitoramento.
    Verifica: API, FFmpeg, Ollama.
    """
    ffmpeg_ok = check_ffmpeg()
    ollama_ok = check_ollama()

    checks = {
        "api": True,
        "ffmpeg": ffmpeg_ok,
        "ollama": ollama_ok
    }

    all_healthy = all(checks.values())
    status = "ok" if all_healthy else "degraded"

    logger.info("health_check", status=status, checks=checks)

    return JSONResponse(
        status_code=200 if all_healthy else 503,
        content={
            "status": status,
            "checks": checks,
            "version": "1.3"
        }
    )


@app.post("/processar")
async def processar_video(
    request: Request,
    file: UploadFile = File(...),
    duracao_alvo: int = Form(180),
    plataforma: str = Form("web"),
    texto_materia: str = Form(""),
    prompt_customizado: str = Form(""),
    programa: str = Form(""),
    editoria: str = Form(""),
    perfil: str = Form("")
):
    correlation_id = structlog.contextvars.get_contextvars().get("correlation_id", "unknown")

    # Validação de tipo de arquivo
    if not file.content_type or file.content_type not in ALLOWED_VIDEO_TYPES:
        logger.warning("upload_invalid_type", filename=file.filename, content_type=file.content_type, correlation_id=correlation_id)
        raise HTTPException(status_code=400, detail=f"Tipo de arquivo não permitido. Use: {', '.join(ALLOWED_VIDEO_TYPES)}")

    # Validação de tamanho (streaming - verifica Content-Length se disponível)
    content_length = request.headers.get("Content-Length")
    if content_length and int(content_length) > MAX_UPLOAD_SIZE:
        logger.warning("upload_too_large", filename=file.filename, size=int(content_length), max=MAX_UPLOAD_SIZE, correlation_id=correlation_id)
        raise HTTPException(status_code=413, detail=f"Arquivo muito grande. Máximo: {MAX_UPLOAD_SIZE // (1024*1024*1024)}GB")

    # Validação de duração alvo
    if not 5 <= duracao_alvo <= 600:
        raise HTTPException(status_code=400, detail="Duração alvo deve estar entre 5 e 600 segundos")

    # Validação de plataforma
    if plataforma.lower() not in ("web", "tv"):
        raise HTTPException(status_code=400, detail="Plataforma deve ser 'web' ou 'tv'")

    # Nome de arquivo seguro para temp (evita path traversal)
    safe_filename = "".join(c for c in file.filename if c.isalnum() or c in "._-")[:100]
    temp_path = f"temp_{correlation_id}_{safe_filename}"

    logger.info("upload_start", filename=file.filename, content_type=file.content_type, duracao_alvo=duracao_alvo, plataforma=plataforma, correlation_id=correlation_id)

    try:
        # Stream do upload para arquivo temp (evita carregar tudo na memória)
        bytes_written = 0
        with open(temp_path, "wb") as buffer:
            while chunk := await file.read(1024 * 1024):  # 1MB chunks
                bytes_written += len(chunk)
                if bytes_written > MAX_UPLOAD_SIZE:
                    buffer.close()
                    os.remove(temp_path)
                    logger.warning("upload_exceeded_limit", filename=file.filename, bytes_written=bytes_written, correlation_id=correlation_id)
                    raise HTTPException(status_code=413, detail=f"Arquivo muito grande. Máximo: {MAX_UPLOAD_SIZE // (1024*1024*1024)}GB")
                buffer.write(chunk)

        logger.info("upload_complete", filename=file.filename, bytes=bytes_written, correlation_id=correlation_id)

        contexto = f"Programa: {programa}, Editoria: {editoria}, Perfil: {perfil}"

        start_pipeline = time.time()
        resultados = executar_pipeline(temp_path, duracao_alvo, plataforma, texto_materia, prompt_customizado, contexto)
        pipeline_duration_ms = int((time.time() - start_pipeline) * 1000)

        # Move arquivos para pasta de output e retorna URLs relativas
        urls = []
        for r in resultados:
            if os.path.exists(r):
                dest = os.path.join(OUTPUT_DIR, os.path.basename(r))
                shutil.move(r, dest)
                urls.append(f"/output/{os.path.basename(r)}")

        logger.info("pipeline_complete", outputs=len(urls), duration_ms=pipeline_duration_ms, correlation_id=correlation_id)

        return JSONResponse(status_code=200, content={"status": "success", "arquivos": urls})

    except HTTPException:
        raise
    except Exception as e:
        logger.error("pipeline_error", error=str(e), correlation_id=correlation_id)
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)