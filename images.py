import asyncio
import base64
import json
import re
import uuid
from pathlib import Path

import httpx

MYIMG_BASE = "https://api.myimg.ai/api"
WEBSITE = "myimg"
REF_PAGE = "/ai-image-generator"
POLL_SECONDS = 3
MAX_POLLS = 80
CREDIT_FLOOR = 6
TIMEOUT = 30.0

EXT_MIME = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp", "gif": "image/gif"}
MIME_EXT = {m: e for e, m in EXT_MIME.items()}
NAME_RE = re.compile(r"[0-9a-f]{32}\.(png|jpg|webp|gif)")


class ImageError(Exception):
    def __init__(self, message: str, *, auth: bool = False, low_credits: bool = False):
        super().__init__(message)
        self.auth = auth
        self.low_credits = low_credits


def image_url(name: str) -> str:
    return f"/api/images/{name}"


class ImageStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def save(self, data: bytes, mime: str) -> str:
        name = f"{uuid.uuid4().hex}.{MIME_EXT.get(mime, 'png')}"
        (self.root / name).write_bytes(data)
        return name

    def load(self, name: str) -> tuple[bytes, str]:
        if not NAME_RE.fullmatch(name):
            raise ImageError("unknown image")
        path = self.root / name
        if not path.is_file():
            raise ImageError("unknown image")
        return path.read_bytes(), EXT_MIME[name.rsplit(".", 1)[1]]


class MyImg:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client
        self.token: str | None = None
        self.credits: float | None = None
        self._login_lock = asyncio.Lock()
        self._paid_lock = asyncio.Lock()

    async def _request(self, method, endpoint, *, params=None, body=None, auth=True):
        headers = {}
        if auth:
            if not self.token:
                raise ImageError("Not logged in to myimg")
            headers["Authorization"] = self.token
        try:
            res = await self.client.request(method, f"{MYIMG_BASE}/{endpoint}", params=params,
                                            json=body, headers=headers, timeout=TIMEOUT)
        except httpx.TimeoutException:
            raise ImageError("myimg request timed out")
        if res.status_code in (401, 403):
            raise ImageError("myimg rejected the session", auth=True)
        if res.status_code != 200:
            raise ImageError(f"myimg HTTP {res.status_code}")
        data = res.json()
        if data.get("code") != 200:
            msg = data.get("message") or "myimg request failed"
            raise ImageError(msg, auth=bool(re.search(r"token|login|session", msg, re.I)))
        return data

    async def _login(self):
        data = await self._request("POST", "account/login", auth=False, body={
            "device": {"lang": "en-US", "platform": "Server", "userAgent": "CatAI",
                       "screenWidth": 0, "screenHeight": 0, "screenColorDepth": 0, "screenPixelDepth": 0},
            "platform": "guest", "refPage": REF_PAGE, "website": WEBSITE,
            "utmInfo": {"landingPage": REF_PAGE, "loginPage": REF_PAGE},
        })
        self.token = data["result"]["token"]
        self.credits = None

    async def _ensure_session(self):
        if self.token:
            return
        async with self._login_lock:  # single-flight: concurrent jobs share one login
            if not self.token:
                await self._login()

    async def _renew(self):
        self.token = None
        await self._ensure_session()

    async def _call(self, method, endpoint, **kw):
        await self._ensure_session()
        try:
            return await self._request(method, endpoint, auth=True, **kw)
        except ImageError as e:
            if not e.auth:
                raise
            await self._renew()
            return await self._request(method, endpoint, auth=True, **kw)

    async def _refresh_credits(self):
        data = await self._call("GET", "account/detail", params={"website": WEBSITE})
        n = (data.get("result") or {}).get("credits")
        self.credits = n if isinstance(n, (int, float)) else None

    async def _ensure_credits(self):
        try:
            await self._refresh_credits()
        except ImageError:
            pass
        if self.credits is None or self.credits >= CREDIT_FLOOR:
            return
        await self._renew()
        try:
            await self._refresh_credits()
        except ImageError:
            pass
        if self.credits is not None and self.credits < CREDIT_FLOOR:
            raise ImageError(
                f"Image credits are too low ({self.credits} left) even after renewing the session. "
                "Add credits to your myimg account and try again.", low_credits=True)

    async def _paid(self, submit):
        """Serializes the balance check and paid submit so parallel jobs can't overspend."""
        async def attempt():
            async with self._paid_lock:
                await self._ensure_credits()
                return await submit()
        try:
            return await attempt()
        except ImageError as e:
            if e.low_credits or "credit" not in str(e).lower():
                raise
            await self._renew()
            return await attempt()

    async def _upload(self, data: bytes, content_type: str) -> str:
        pres = await self._call("POST", "upload/presign", params={
            "action_type": "image_image_to_image", "content_type": content_type, "file_size": len(data)})
        r = pres["result"]
        if len(data) > r["maxFileSizeBytes"]:
            raise ImageError("Image exceeds myimg's maximum upload size")
        res = await self.client.put(r["presignUrl"], content=data, headers={"Content-Type": content_type})
        if not res.is_success:
            raise ImageError(f"myimg upload failed: HTTP {res.status_code}")
        return r["url"]

    @staticmethod
    def _action_id(gen: dict) -> str:
        return gen.get("actionId") or (gen.get("result") or {}).get("actionId")

    async def _wait(self, action_id: str) -> str:
        for _ in range(MAX_POLLS):
            data = await self._call("GET", "action/info", params={"action_id": action_id, "website": WEBSITE})
            result = data.get("result") or {}
            status = result.get("status")
            if status == "success":
                response = result.get("response")
                if isinstance(response, str):
                    response = json.loads(response)
                if response.get("code") != 200:
                    raise ImageError(response.get("message") or "Generation failed")
                return response["resultUrl"]
            if status not in ("pending", "running"):
                raise ImageError(f"Generation failed: {status}")
            await asyncio.sleep(POLL_SECONDS)
        raise ImageError("Generation timed out")

    async def txt2img(self, prompt: str, width: int, height: int) -> str:
        gen = await self._paid(lambda: self._call("POST", "image/text-to-image-v2", body={
            "prompt": prompt, "width": width, "height": height,
            "refPage": REF_PAGE, "website": WEBSITE}))
        return await self._wait(self._action_id(gen))

    async def img2img(self, data: bytes, content_type: str, prompt: str) -> str:
        async def submit():
            image_url_ = await self._upload(data, content_type)
            return await self._call("POST", "image/image-to-image", body={
                "imageUrl": image_url_, "style": prompt, "styleId": "custom", "website": WEBSITE,
                "refPage": "/ai-image-to-image-generator"})
        gen = await self._paid(submit)
        return await self._wait(self._action_id(gen))

    async def download(self, url: str) -> tuple[bytes, str]:
        res = await self.client.get(url, timeout=60.0)
        if not res.is_success:
            raise ImageError(f"Could not download the image: HTTP {res.status_code}")
        mime = res.headers.get("content-type", "image/png").split(";")[0].strip()
        return res.content, mime


async def load_source(ref: str, store: ImageStore, myimg: MyImg) -> tuple[bytes, str]:
    """Turns a page reference into bytes: data URL, stored image, or old myimg link."""
    if ref.startswith("data:"):
        header, b64 = ref.split(",", 1)
        mime = header[5:].split(";")[0]
        if mime not in MIME_EXT:
            raise ImageError(f"unsupported image type: {mime}")
        return base64.b64decode(b64), mime
    if ref.startswith("http"):
        return await myimg.download(ref)
    return store.load(ref.rsplit("/", 1)[-1])


async def run_batch(count: int, task, *, concurrency: int = 3, retries: int = 2):
    """Runs task `count` times. Returns (successes, error messages). Credit errors are not retried."""
    sem = asyncio.Semaphore(concurrency)

    async def one():
        async with sem:
            for attempt in range(retries + 1):
                try:
                    return "ok", await task()
                except Exception as e:
                    msg = str(e) or e.__class__.__name__
                    transient = "credit" not in msg.lower()
                    if transient and attempt < retries:
                        await asyncio.sleep(1.5 * (attempt + 1))
                        continue
                    return "err", msg

    outcomes = await asyncio.gather(*(one() for _ in range(count)))
    ok = [v for s, v in outcomes if s == "ok"]
    errors = [v for s, v in outcomes if s == "err"]
    if not ok:
        raise ImageError(errors[0] if errors else "Generation failed")
    return ok, errors