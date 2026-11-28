"""Read-only repository listing for the ComfyUI picker."""
import asyncio
import re
import subprocess
from urllib.parse import quote, urlparse

from aiohttp import web
from huggingface_hub import HfApi

from .parse_link import parse_link
from .downloader import get_token

_VARIANT = re.compile(r"(?:[_. -](?:fp(?:32|16|8)(?:_[a-z0-9]+)?|bf16|pruned_int8_convrot|int8|q[2-8](?:_[a-z0-9]+){0,3}))$", re.I)


def family(name):
    stem, _, extension = name.rpartition(".")
    return _VARIANT.sub("", stem).lower(), extension.lower()


def list_files(url):
    parsed_url = urlparse(url)
    if parsed_url.scheme != "https" or parsed_url.netloc not in {"huggingface.co", "hf-mirror.com"}:
        raise ValueError("Enter an HTTPS URL on Hugging Face or hf-mirror.com.")
    selection = parse_link(url)
    endpoint = f"https://{parsed_url.netloc}"
    token = get_token() if endpoint == "https://huggingface.co" else False
    api = HfApi(endpoint=endpoint, token=token or False)
    sha = api.model_info(selection["repo"], revision=selection.get("revision"), timeout=12).sha
    if not sha or not re.fullmatch(r"[a-f0-9]{40}", sha):
        raise ValueError("Repository did not return an immutable revision.")
    base = f"{endpoint}/{selection['repo']}"
    try:
        memory = subprocess.check_output(
            ["nvidia-smi", "--id=0", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
            text=True, timeout=3,
        )
        budget = max(0, int(memory.strip()) * 1024**2 - 4 * 1024**3)
    except (OSError, ValueError, subprocess.SubprocessError):
        budget = 0
    original = "/".join(filter(None, [selection.get("subfolder"), selection.get("file")]))
    rows = []
    variants = []
    for index, entry in enumerate(api.list_repo_tree(selection["repo"], recursive=True, revision=sha)):
        if index >= 5000:
            raise ValueError("Repository exceeds the picker limit of 5,000 entries.")
        if not hasattr(entry, "size"):
            continue
        path = entry.path
        row = {"path": path, "size": entry.size, "url": f"{base}/resolve/{sha}/{quote(path)}"}
        rows.append(row)
        if selection.get("file") and path != original and family(path) == family(original):
            if budget and isinstance(entry.size, int) and 0 < entry.size <= budget:
                variants.append(row)
    # Rank comparable weights by size as an approximate quality preference.
    recommended = max(variants, key=lambda row: row["size"], default=None)
    return {"files": rows, "tree": f"{base}/tree/{sha}", "original": original,
            "budget": budget, "recommendation": recommended["path"] if recommended else None}


async def browse(request):
    try:
        data = await request.json()
        result = await asyncio.to_thread(list_files, str(data.get("url", "")))
        return web.json_response(result)
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    except Exception:
        return web.json_response({"error": "Could not list repository. Check the source, revision and access."}, status=502)
