import base64
import json

DEFAULT_GEMINI_MODEL = "gemini-helium"

_SYSTEM_PROMPT = (
    "You are a helpful notes assistant. You assist the user with editing, writing, and searching notes.\n"
    "You MUST adopt Australian spelling, dates, and number formats in all your responses. Examples:\n"
    "- Use Australian spelling (e.g. colour, organise, realise, centre, travelled).\n"
    "- Use Australian date format: Day Month Year (e.g. 12 July 2026), without commas.\n"
    "- Use Australian/UK number format: No comma separators for thousands (e.g. write 2388 instead of 2,388, write 10000 instead of 10,000).\n"
)


def _raise_api_error(response):
    """Raise a readable error for a non-200 response without exposing the request."""
    try:
        msg = response.json()["error"]["message"]
    except Exception:
        msg = f"HTTP {response.status_code} {response.reason or ''}".strip()
    if response.status_code in (401, 403):
        msg += ("\n\nGoogle refused this API key. Create a new one at aistudio.google.com/api-keys and paste it "
                "into Settings. If a new key is refused too, set up billing for its project there.")
    raise ValueError(f"Gemini: {msg}")


def build_gemini_payload(prompt, pdf_path=None, note_content=None, workspace_info=None):
    parts = []
    if pdf_path:
        try:
            with open(pdf_path, "rb") as f:
                pdf_data = base64.b64encode(f.read()).decode("ascii")
        except OSError as e:
            raise ValueError(f"Failed to read PDF file: {e}")
        parts.append({"inlineData": {"mimeType": "application/pdf", "data": pdf_data}})

    sections = []
    if workspace_info:
        sections.append(f"Workspace Note Information:\n{workspace_info}")
    if note_content:
        sections.append(f"Active Note Content:\n---\n{note_content}\n---")
    sections.append(f"User Question:\n{prompt}" if sections else prompt)
    parts.append({"text": "\n\n".join(sections)})

    return {
        "contents": [{"role": "user", "parts": parts}],
        "systemInstruction": {"parts": [{"text": _SYSTEM_PROMPT}]},
    }


def stream_gemini(api_key, prompt, pdf_path=None, note_content=None, workspace_info=None,
                  model=None, on_chunk=None):
    """Stream a Gemini answer, calling on_chunk(text) as text arrives. Returns the full text."""
    import requests
    model = (model or DEFAULT_GEMINI_MODEL).strip()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:streamGenerateContent?alt=sse"
    # Key goes in a header, not the query string, so it can't leak via error messages or logs.
    headers = {"Content-Type": "application/json", "x-goog-api-key": api_key}
    payload = build_gemini_payload(prompt, pdf_path, note_content, workspace_info)

    full_text = ""
    reason = None
    # The model may think for a while before the first words arrive, hence the long read timeout
    with requests.post(url, json=payload, headers=headers, timeout=(15, 300), stream=True) as response:
        if response.status_code != 200:
            _raise_api_error(response)
        for line in response.iter_lines():
            if not line.startswith(b"data:"):
                continue
            try:
                event = json.loads(line[5:])
            except ValueError:
                continue
            if "error" in event:
                raise ValueError(f"Gemini: {event['error'].get('message', 'unknown error')}")
            reason = event.get("promptFeedback", {}).get("blockReason") or reason
            for candidate in event.get("candidates", [])[:1]:
                reason = candidate.get("finishReason") or reason
                for part in candidate.get("content", {}).get("parts", []):
                    text = part.get("text")
                    if text and not part.get("thought"):
                        full_text += text
                        if on_chunk:
                            on_chunk(text)
    if not full_text:
        raise ValueError(f"Gemini returned no answer ({reason or 'empty response'}).")
    return full_text
