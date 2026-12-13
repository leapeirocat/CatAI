import asyncio
import json
import logging
import re
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from platformdirs import user_data_dir

import leo
from agent import ImageTools, run_chat
from config import CONFIG
from images import ImageError, ImageStore, MyImg, image_url, load_source, run_batch

log = logging.getLogger("catai")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

BASE = Path(getattr(sys, "_MEIPASS", Path(__file__).parent))
DATA_DIR = Path(user_data_dir("CatAI"))
MODELS = ["automatic", "qwen-14b-instruct", "glm-4-7-flash", "bedrock-openai.gpt-5.6-luna", "claude-3-haiku"]
ALLOWED_IMAGE_TYPES = ("image/png", "image/jpeg", "image/webp", "image/gif")
MAX_IMAGE_BYTES = 16 * 1024 * 1024

# Neutral rewriting instructions for the prompt enhancer.
ENHANCE_INSTRUCTIONS = {
    "gen": "You rewrite a short image-generation request into one detailed prompt for a text-to-image model. Keep the user's intent and every named subject. Add concrete details about subject, setting, composition, lighting, color palette and style. Output only the rewritten prompt, with no quotes, labels or explanation.",
    "modif": "You rewrite a short image-editing request into one precise instruction for an image-to-image model. Say exactly what to change and what to keep, and specify style, lighting, color and structural adjustments. Output only the instruction, with no quotes, labels or explanation.",
}


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


@asynccontextmanager
async def lifespan(app: FastAPI):
    client = httpx.AsyncClient(http2=True, follow_redirects=True, timeout=httpx.Timeout(300.0))
    app.state.http = client
    app.state.myimg = MyImg(client)
    app.state.store = ImageStore(DATA_DIR / "images")
    try:
        yield
    finally:
        await client.aclose()


app = FastAPI(title="CatAI", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")


@app.exception_handler(ApiError)
async def api_error(request: Request, exc: ApiError):
    return JSONResponse({"error": exc.message}, status_code=exc.status)


async def read_json(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        raise ApiError(400, "invalid JSON")
    if not isinstance(body, dict):
        raise ApiError(400, "request body must be a JSON object")
    return body


def validate_messages(messages: list) -> str | None:
    for i, msg in enumerate(messages):
        if not isinstance(msg, dict):
            return f"messages[{i}] must be an object"
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict):
                return f"messages[{i}].content parts must be objects"
            if part.get("type") != "image_url":
                continue
            url = (part.get("image_url") or {}).get("url", "")
            if url.startswith("data:"):
                try:
                    header, b64 = url.split(",", 1)
                except ValueError:
                    return f"messages[{i}] has a malformed data URL"
                mime = header[5:].split(";")[0]
                if mime not in ALLOWED_IMAGE_TYPES:
                    return f"unsupported image type: {mime}"
                if len(b64) * 3 // 4 > MAX_IMAGE_BYTES:
                    return "image exceeds 16 MB limit"
            elif not url.startswith(("http://", "https://")):
                return f"messages[{i}] image_url must be a data: or http(s): URL"
    return None


def clamp_size(v) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        return 1024
    return n if n in (512, 768, 1024) else 1024


def clamp_count(v) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        n = 1
    return min(16, max(1, n))


@app.get("/")
async def index():
    return FileResponse(BASE / "static" / "index.html")


@app.get("/api/models")
async def models():
    return {"models": MODELS}


@app.post("/api/chat")
async def chat(request: Request):
    body = await read_json(request)
    messages = body.get("messages") or []
    if not isinstance(messages, list):
        raise ApiError(400, "messages must be a list")
    err = validate_messages(messages)
    if err:
        raise ApiError(400, err)
    clean = [{k: m[k] for k in ("role", "content", "tool_calls", "tool_call_id") if k in m} for m in messages]
    images = [x for x in body.get("images") or [] if isinstance(x, str)]
    st = request.app.state
    image_tools = ImageTools(st.myimg, st.store, images)
    queue: asyncio.Queue = asyncio.Queue()

    async def emit(event: dict):
        await queue.put(event)

    async def produce():
        try:
            await run_chat(client=st.http, messages=clean, model=str(body.get("model") or CONFIG["default_model"]),
                           temperature=body.get("temperature"), max_tokens=body.get("max_tokens"),
                           image_tools=image_tools, emit=emit)
            await emit({"type": "done"})
        except leo.LeoError as e:
            await emit({"type": "error", "message": f"Brave Leo HTTP {e.status}: {e}"})
        except Exception as e:
            log.exception("chat failed")
            await emit({"type": "error", "message": str(e) or e.__class__.__name__})
        finally:
            queue.put_nowait(None)

    task = asyncio.create_task(produce())

    async def stream():
        try:
            while True:
                event = await queue.get()
                if event is None:
                    break
                yield f"data: {json.dumps(event)}\n\n"
        finally:
            task.cancel()  # stop Leo when the client stops or disconnects

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


@app.post("/api/enhance")
async def enhance(request: Request):
    body = await read_json(request)
    mode = body.get("mode")
    prompt = str(body.get("prompt", "")).strip()
    if mode not in ENHANCE_INSTRUCTIONS:
        raise ApiError(400, "unknown mode")
    if not prompt:
        raise ApiError(400, "Write a prompt to enhance first")
    messages = [{"role": "system", "content": ENHANCE_INSTRUCTIONS[mode]},
                {"role": "user", "content": prompt}]
    parts = []
    try:
        async for chunk in leo.stream_chat(request.app.state.http, messages,
                                           model=str(body.get("model") or CONFIG["default_model"]),
                                           temperature=0.7, max_tokens=300):
            d = leo.delta_of(chunk)
            if d:
                parts.append(leo.text_of(d.get("content")))
    except leo.LeoError as e:
        raise ApiError(502, f"Brave Leo HTTP {e.status}")
    text = re.sub(r'^["\'\u201c]+|["\'\u201d]+$', "", "".join(parts).strip()).strip()
    if not text:
        raise ApiError(502, "the model returned an empty prompt")
    return {"text": text}


@app.post("/api/images/generate")
async def generate(request: Request):
    body = await read_json(request)
    prompt = str(body.get("prompt", "")).strip()
    if not prompt:
        raise ApiError(400, "Describe the image first")
    w, h = clamp_size(body.get("width")), clamp_size(body.get("height"))
    count = clamp_count(body.get("count"))
    st = request.app.state

    async def task():
        url = await st.myimg.txt2img(prompt, w, h)
        data, mime = await st.myimg.download(url)
        return st.store.save(data, mime)

    return await _batch_response(count, task)


@app.post("/api/images/edit")
async def edit(request: Request):
    body = await read_json(request)
    prompt = str(body.get("prompt", "")).strip()
    source = body.get("source")
    if not isinstance(source, str) or not source:
        raise ApiError(400, "Add a source image first")
    if not prompt:
        raise ApiError(400, "Describe the change")
    count = clamp_count(body.get("count"))
    st = request.app.state
    try:
        data, mime = await load_source(source, st.store, st.myimg)
    except ImageError as e:
        raise ApiError(400, str(e))

    async def task():
        url = await st.myimg.img2img(data, mime, prompt)
        out, out_mime = await st.myimg.download(url)
        return st.store.save(out, out_mime)

    return await _batch_response(count, task)


async def _batch_response(count: int, task):
    try:
        names, errors = await run_batch(count, task)
    except ImageError as e:
        raise ApiError(502, str(e))
    return {"images": [{"name": n, "url": image_url(n)} for n in names], "errors": errors}


@app.post("/api/images")
async def upload(request: Request):
    mime = request.headers.get("content-type", "").split(";")[0].strip()
    if mime not in ALLOWED_IMAGE_TYPES:
        raise ApiError(400, f"unsupported image type: {mime}")
    data = await request.body()
    if len(data) > MAX_IMAGE_BYTES:
        raise ApiError(413, "image is too large")
    name = request.app.state.store.save(data, mime)
    return {"name": name, "url": image_url(name)}


@app.get("/api/images/{name}")
async def get_image(name: str, request: Request):
    try:
        data, mime = request.app.state.store.load(name)
    except ImageError:
        raise ApiError(404, "not found")
    return Response(content=data, media_type=mime, headers={"Cache-Control": "max-age=31536000, immutable"})