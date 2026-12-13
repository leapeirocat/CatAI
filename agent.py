import asyncio
import json

import httpx

import leo
from images import ImageStore, MyImg, image_url, load_source

MAX_TOOL_ROUNDS = 4
SIZES = {512, 768, 1024}

IMAGE_TOOLS = [
    {"type": "function", "function": {
        "name": "txt2img",
        "description": "Generate an image from a text description. Use when the user asks to create, draw, or make a picture.",
        "parameters": {"type": "object", "properties": {
            "prompt": {"type": "string", "description": "Detailed description of the image to generate"},
            "width": {"type": "integer", "enum": [512, 768, 1024]},
            "height": {"type": "integer", "enum": [512, 768, 1024]}},
            "required": ["prompt"]}}},
    {"type": "function", "function": {
        "name": "img2img",
        "description": "Restyle an image from this conversation (uploaded by the user or generated earlier) and return the new image. Use when the user asks to transform, restyle, or convert a picture.",
        "parameters": {"type": "object", "properties": {
            "prompt": {"type": "string", "description": "What to change in the image, e.g. 'turn it into a watercolor painting'"},
            "image_number": {"type": "integer", "description": "1-based index of the image in the conversation, oldest first. Omit for the most recent image."}},
            "required": ["prompt"]}}},
]


def clamp_size(v) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        return 1024
    return n if n in SIZES else 1024


class RoundParser:
    """Collects one model round. Calls to brave_* tools are run by Leo itself and are skipped."""

    def __init__(self):
        self.text = ""
        self.calls: dict[str, dict] = {}
        self._server_keys: set[str] = set()
        self._key_by_index: dict[int, str] = {}

    def feed(self, chunk: dict) -> str:
        delta = leo.delta_of(chunk)
        if not delta:
            return ""
        piece = leo.text_of(delta.get("content"))
        self.text += piece
        for tc in delta.get("tool_calls") or []:
            i = tc.get("index") if isinstance(tc.get("index"), int) else 0
            if tc.get("id"):
                self._key_by_index[i] = tc["id"]
            key = self._key_by_index.get(i, f"idx{i}")
            name = (tc.get("function") or {}).get("name") or ""
            if tc.get("output_content") or name.startswith("brave_"):
                self._server_keys.add(key)
            if key in self._server_keys:
                continue
            call = self.calls.setdefault(key, {"id": tc.get("id") or key, "type": "function",
                                               "function": {"name": "", "arguments": ""}})
            if tc.get("id"):
                call["id"] = tc["id"]
            fn = tc.get("function") or {}
            if fn.get("name") and not call["function"]["name"]:
                call["function"]["name"] = fn["name"]
            if fn.get("arguments"):
                call["function"]["arguments"] += fn["arguments"]
        return piece


class ImageTools:
    def __init__(self, myimg: MyImg, store: ImageStore, images: list[str]):
        self.myimg = myimg
        self.store = store
        self.images = list(images)  # conversation images, oldest first; grows as we generate

    async def run(self, name: str, args: dict, emit) -> dict:
        prompt = str(args.get("prompt", "")).strip()
        if not prompt:
            raise ValueError("prompt is required")
        if name == "txt2img":
            w, h = clamp_size(args.get("width")), clamp_size(args.get("height"))
            url = await self.myimg.txt2img(prompt, w, h)
            data, mime = await self.myimg.download(url)
            ref = self.store.save(data, mime)
            self.images.append(ref)
            await emit({"type": "image", "url": image_url(ref)})
            return {"ok": True, "message": "Image generated and shown to the user.", "width": w, "height": h}
        if name == "img2img":
            if not self.images:
                raise ValueError("No image found in this conversation")
            n = args.get("image_number")
            idx = n - 1 if isinstance(n, int) and 1 <= n <= len(self.images) else len(self.images) - 1
            data, mime = await load_source(self.images[idx], self.store, self.myimg)
            url = await self.myimg.img2img(data, mime, prompt)
            out, out_mime = await self.myimg.download(url)
            ref = self.store.save(out, out_mime)
            self.images.append(ref)
            await emit({"type": "image", "url": image_url(ref)})
            return {"ok": True, "message": "Image generated and shown to the user."}
        raise ValueError(f"Unknown tool: {name}")


async def _run_call(call: dict, image_tools: ImageTools, emit) -> dict:
    name = call["function"]["name"] or "unknown"
    try:
        args = json.loads(call["function"]["arguments"] or "{}")
        await emit({"type": "status", "text": f"⚙ Running {name}…"})
        payload = await image_tools.run(name, args, emit)
    except Exception as e:  # tool errors go back to the model as results
        payload = {"ok": False, "error": str(e)}
        await emit({"type": "notice", "text": f"{name} failed"})
    return {"role": "tool", "tool_call_id": call["id"], "content": json.dumps(payload)}


async def run_chat(*, client: httpx.AsyncClient, messages: list, model: str, temperature,
                   max_tokens, image_tools: ImageTools, emit) -> None:
    working = list(messages)
    for rnd in range(MAX_TOOL_ROUNDS + 1):
        offer = IMAGE_TOOLS if rnd < MAX_TOOL_ROUNDS else None  # last round forces a text answer
        parser = RoundParser()
        async for chunk in leo.stream_chat(client, working, model=model, tools=offer,
                                           temperature=temperature, max_tokens=max_tokens):
            piece = parser.feed(chunk)
            if piece:
                await emit({"type": "delta", "text": piece})
        if not parser.calls:
            return
        await emit({"type": "clear"})  # drop any preamble text before the tool status
        working.append({"role": "assistant", "content": parser.text or None,
                        "tool_calls": list(parser.calls.values())})
        results = await asyncio.gather(*(_run_call(c, image_tools, emit) for c in parser.calls.values()))
        working.extend(results)
        await emit({"type": "status", "text": ""})
    raise RuntimeError("Stopped after too many tool calls")