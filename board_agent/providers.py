"""Model backends for the tool-calling agent loop.

Every provider exposes the same tiny contract::

    turn = provider.complete(system, messages, tools)

``messages`` is a list of neutral dicts::

    {"role": "user"|"assistant"|"tool", "text": str, "images": [base64, ...],
     "tool_calls": [{"id", "name", "arguments"}], "tool_call_id": str, "name": str}

and ``turn`` is ``{"text": str, "tool_calls": [...], "provider": str, "model": str}``.

No provider ever grants the model a host tool.  The only callable tools are the
seven read-only hardware and knowledge tools defined in :mod:`board_agent.tools`, and they are
executed by Python — never by the model process.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DSH_FALLBACK = "C:/dsh/resources/runtime/cli/bin/dsh.cmd"
DRIVER = Path(__file__).with_name("model_driver.cjs")


class ProviderError(RuntimeError):
    """The backend could not produce a turn."""


class Provider:
    name = "base"

    def __init__(self):
        self._model = "unknown"

    @property
    def model(self):
        return self._model

    def describe(self):
        return {"provider": self.name, "model": self._model}

    def complete(self, system, messages, tools):  # pragma: no cover - interface
        raise NotImplementedError


def _redact(text, *secrets):
    """Never let a key reach an error message, a log line or the session file."""
    out = str(text)
    for secret in secrets:
        if secret and len(secret) >= 4:
            out = out.replace(secret, "***")
    return out


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Block cross-origin or HTTPS->HTTP redirects when carrying auth headers."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        src = urllib.parse.urlsplit(req.full_url)
        dst = urllib.parse.urlsplit(urllib.parse.urljoin(req.full_url, newurl))
        auth_keys = {k.lower() for k, _ in req.header_items()} & {"authorization", "x-goog-api-key"}
        if auth_keys:
            if (src.scheme.lower() == "https" and dst.scheme.lower() != "https") or (
                (src.scheme.lower(), src.netloc.lower()) != (dst.scheme.lower(), dst.netloc.lower())
            ):
                raise ProviderError("模型接口返回跨源或降级重定向，已拦截以防鉴权密钥泄露。")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_HTTP_OPENER = urllib.request.build_opener(_SafeRedirectHandler)
_DEFAULT_URLOPEN = urllib.request.urlopen


def _post_json(url, payload, headers, timeout=170, secrets=()):
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json", **headers})
    try:
        open_fn = (_HTTP_OPENER.open if urllib.request.urlopen is _DEFAULT_URLOPEN
                   else urllib.request.urlopen)
        with open_fn(request, timeout=timeout) as response:
            raw_body = response.read().decode("utf-8", "replace")
            try:
                return json.loads(raw_body)
            except json.JSONDecodeError as exc:
                raise ProviderError(_redact(f"模型接口返回的不是有效 JSON：{raw_body[:200]}", *secrets)) from exc
    except urllib.error.HTTPError as exc:
        # Redact BEFORE truncating so a secret straddling the 400-char boundary
        # cannot survive partially unredacted.
        raw_detail = exc.read().decode("utf-8", "replace")
        detail = _redact(raw_detail, *secrets)[:400]
        raise ProviderError(f"模型接口返回 {exc.code}：{detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ProviderError(_redact(f"无法连接模型接口：{exc}", *secrets)) from exc


def _data_url(image):
    return "data:image/jpeg;base64," + image


def _normalize_openai_base(url: str | None) -> str:
    cleaned = (url or "").strip().rstrip("/")
    if cleaned.lower().endswith("/chat/completions"):
        cleaned = cleaned[:-len("/chat/completions")].rstrip("/")
    return cleaned


class OpenAICompatProvider(Provider):
    """Any OpenAI-compatible multimodal endpoint (DeepSeek, OpenRouter, Ollama…)."""

    name = "openai_compat"

    def __init__(self, base=None, key=None, model=None):
        super().__init__()
        env_base = _normalize_openai_base(os.getenv("BOARD_AGENT_API_BASE"))
        env_key = os.getenv("BOARD_AGENT_API_KEY") or ""
        norm_base = _normalize_openai_base(base)
        self.base = norm_base or env_base
        # A caller-supplied endpoint must never receive the server's own key.
        if norm_base and norm_base != env_base:
            self.key = key or ""
        else:
            self.key = key or env_key
        self._model = model or os.getenv("BOARD_AGENT_MODEL") or "gpt-4o-mini"
        if not self.base:
            raise ProviderError("未配置 BOARD_AGENT_API_BASE。")

    def complete(self, system, messages, tools):
        payload = {"model": self._model, "messages": [{"role": "system", "content": system}]}
        for message in messages:
            if message["role"] == "user":
                images = list(message.get("images") or ())
                if images:
                    content = [{"type": "text", "text": message.get("text", "")}]
                    content += [{"type": "image_url", "image_url": {"url": _data_url(image)}}
                                for image in images]
                else:
                    content = message.get("text", "")
                payload["messages"].append({"role": "user", "content": content})
            elif message["role"] == "assistant":
                entry = {"role": "assistant", "content": message.get("text") or None}
                if message.get("tool_calls"):
                    entry["tool_calls"] = [
                        {"id": call["id"], "type": "function",
                         "function": {"name": call["name"],
                                      "arguments": json.dumps(call["arguments"],
                                                              ensure_ascii=False)}}
                        for call in message["tool_calls"]]
                payload["messages"].append(entry)
            else:
                payload["messages"].append({
                    "role": "tool", "tool_call_id": message["tool_call_id"],
                    "content": message.get("text", "")})
        if tools:
            payload["tools"] = [{"type": "function", "function": {
                "name": tool["name"], "description": tool["description"],
                "parameters": tool["parameters"]}} for tool in tools]
            payload["tool_choice"] = "auto"
        data = _post_json(f"{self.base}/chat/completions", payload,
                          {"Authorization": f"Bearer {self.key}"} if self.key else {},
                          secrets=(self.key,))
        try:
            choice = data["choices"][0]["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ProviderError("模型接口返回结构异常。") from exc
        calls = []
        for call in choice.get("tool_calls") or []:
            function = call.get("function") or {}
            try:
                arguments = json.loads(function.get("arguments") or "{}")
            except json.JSONDecodeError:
                arguments = {}
            calls.append({"id": call.get("id") or f"call_{len(calls)}",
                          "name": function.get("name"), "arguments": arguments})
        return {"text": choice.get("content") or "", "tool_calls": calls,
                "provider": self.name, "model": data.get("model") or self._model}


class GeminiProvider(Provider):
    """Google Gemini multimodal API with native function calling."""

    name = "gemini"

    def __init__(self, key=None, model=None):
        super().__init__()
        self.key = key or os.getenv("GEMINI_API_KEY") or ""
        self._model = model or os.getenv("BOARD_AGENT_GEMINI_MODEL") or "gemini-2.5-flash"
        if not self.key:
            raise ProviderError("未配置 GEMINI_API_KEY。")

    def complete(self, system, messages, tools):
        contents = []

        def _append_turn(role, parts):
            if not parts:
                return
            if contents and contents[-1]["role"] == role:
                contents[-1]["parts"].extend(parts)
            else:
                contents.append({"role": role, "parts": list(parts)})

        for message in messages:
            if message["role"] == "user":
                parts = []
                if message.get("text"):
                    parts.append({"text": message["text"]})
                parts += [{"inline_data": {"mime_type": "image/jpeg", "data": image}}
                          for image in message.get("images", ())]
                _append_turn("user", parts or [{"text": ""}])
            elif message["role"] == "assistant":
                parts = [{"text": message["text"]}] if message.get("text") else []
                for call in message.get("tool_calls", ()):
                    fc_part = {"functionCall": {"name": call["name"],
                                                "args": call["arguments"]}}
                    if call.get("thoughtSignature"):
                        fc_part["thoughtSignature"] = call["thoughtSignature"]
                    parts.append(fc_part)
                _append_turn("model", parts)
            else:
                fr_part = {"functionResponse": {
                    "name": message.get("name") or "tool",
                    "response": {"result": message.get("text", "")}}}
                _append_turn("user", [fr_part])
        payload = {"systemInstruction": {"parts": [{"text": system}]},
                   "contents": contents}
        if tools:
            payload["tools"] = [{"functionDeclarations": [
                {"name": tool["name"], "description": tool["description"],
                 "parameters": tool["parameters"]} for tool in tools]}]
        url = ("https://generativelanguage.googleapis.com/v1beta/models/"
               f"{self._model}:generateContent")
        # The key travels in a header, never in the URL, so it cannot leak
        # through an exception string, a proxy log or the session file.
        data = _post_json(url, payload, {"x-goog-api-key": self.key},
                          secrets=(self.key,))
        try:
            parts = data["candidates"][0]["content"]["parts"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ProviderError("Gemini 返回结构异常。") from exc
        text = "".join(part.get("text", "") for part in parts)
        calls = []
        for i, part in enumerate(parts):
            if "functionCall" not in part:
                continue
            call_obj = {"id": part["functionCall"].get("id") or f"call_{i}",
                        "name": part["functionCall"]["name"],
                        "arguments": part["functionCall"].get("args") or {}}
            if part.get("thoughtSignature"):
                call_obj["thoughtSignature"] = part["thoughtSignature"]
            calls.append(call_obj)
        return {"text": text, "tool_calls": calls, "provider": self.name,
                "model": self._model}


class DshProvider(Provider):
    """Local DeepSeek Harness, driven by ``model_driver.cjs``.

    The driver replaces the default runner and passes an explicit tool list, so
    the model process has **no** host tools at all — only the JSON action
    protocol understood by :mod:`board_agent.agent`.
    """

    name = "dsh"

    def __init__(self, executable=None):
        super().__init__()
        self.executable = executable or os.getenv("BOARD_AGENT_DSH") \
            or shutil.which("dsh") or shutil.which("dsh.cmd")
        if not self.executable and Path(DSH_FALLBACK).is_file():
            self.executable = DSH_FALLBACK
        if not self.executable:
            raise ProviderError("找不到 DeepSeek Harness，请设置 BOARD_AGENT_DSH "
                                "或改用离线确定性模式。")

    def complete(self, system, messages, tools):
        request = json.dumps({"system": system, "messages": messages, "tools": tools},
                             ensure_ascii=False)
        try:
            with tempfile.TemporaryDirectory() as folder:
                patch = Path(folder) / "driver.yml"
                patch.write_text(
                    "- id: headless-runner\n  disabled: true\n- insert:\n"
                    "    - id: board-inference\n      name: "
                    + json.dumps(DRIVER.resolve().as_posix(), ensure_ascii=False) + "\n",
                    encoding="utf-8")
                result = subprocess.run(
                    [self.executable, "--profile", "headless", "--patch", str(patch), "-"],
                    input=request, cwd=folder, capture_output=True, encoding="utf-8",
                    errors="replace", timeout=170)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ProviderError(f"Harness 启动或执行失败：{exc}") from exc
        if result.returncode or not result.stdout.strip():
            detail = next((line[13:400] for line in result.stderr.splitlines()
                           if line.startswith("Board Agent: ")), "")
            raise ProviderError("Harness 模型调用失败。" + (detail or "请检查账户连接与模型配置。"))
        try:
            data = json.loads(result.stdout.strip())
        except json.JSONDecodeError as exc:
            raise ProviderError("Harness 驱动返回的不是 JSON。") from exc
        self._model = data.get("model") or self._model
        return {"text": data.get("text", ""),
                "tool_calls": data.get("toolCalls") or [],
                "provider": data.get("provider") or self.name,
                "model": data.get("model") or "unknown"}


class ScriptedProvider(Provider):
    """Deterministic provider used by tests and by the offline demo."""

    name = "scripted"

    def __init__(self, turns):
        super().__init__()
        self.turns = list(turns)
        self.calls = []
        self._model = "scripted"

    def complete(self, system, messages, tools):
        self.calls.append({"system": system, "messages": messages, "tools": tools})
        if not self.turns:
            raise ProviderError("ScriptedProvider 没有剩余回合。")
        turn = self.turns.pop(0)
        return {"text": turn.get("text", ""), "tool_calls": turn.get("tool_calls", []),
                "provider": self.name, "model": turn.get("model", self._model)}


def build(mode, config=None):
    """Instantiate a provider by mode name.

    ``dsh`` deliberately ignores any caller-supplied ``executable``: the
    launcher is resolved from the server environment only, so an HTTP request
    body can never choose which local program gets executed.
    """
    config = config or {}
    if mode in ("auto", None):
        return build_auto(config)
    if mode == "openai_compat":
        return OpenAICompatProvider(config.get("base"), config.get("key"), config.get("model"))
    if mode == "gemini":
        return GeminiProvider(config.get("key"), config.get("model"))
    if mode == "dsh":
        return DshProvider()
    if mode == "scripted":
        return ScriptedProvider(config.get("turns") or [])
    raise ProviderError(f"未知后端模式 {mode}")


def build_auto_candidates(config=None):
    """Return ``(providers, errors)`` in preference order so runtime failures can fall through."""
    config = config or {}
    found, reasons = [], []
    for mode in ("dsh", "openai_compat", "gemini"):
        try:
            found.append(build(mode, config))
        except ProviderError as exc:
            reasons.append(f"{mode}: {_redact(str(exc))}")
    return found, reasons


def build_auto(config=None):
    """Probe the configured backends in order and return the first that exists."""
    found, reasons = build_auto_candidates(config)
    if found:
        return found[0]
    raise ProviderError("没有可用的模型后端（" + "；".join(reasons) + "）")


def available_modes():
    modes = ["offline"]
    if os.getenv("BOARD_AGENT_API_BASE"):
        modes.append("openai_compat")
    if os.getenv("GEMINI_API_KEY"):
        modes.append("gemini")
    if os.getenv("BOARD_AGENT_DSH") or shutil.which("dsh") or shutil.which("dsh.cmd") \
            or Path(DSH_FALLBACK).is_file():
        modes.append("dsh")
    return modes
