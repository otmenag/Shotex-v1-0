"""Подключения к моделям: OpenAI-compatible, Ollama, Custom endpoint, MCP/Bridge (тест), демо."""
from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import threading
import time
from typing import Any

import requests

TIMEOUT = (10, 300)  # connect, read


class AIError(Exception):
    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.message = message
        self.status = status


# ------------------------------------------------------------------ утилиты
def estimate_tokens(text: str) -> int:
    text = text or ""
    return max(1, round(len(text) / 3.6)) if text.strip() else 0


def _redact(text: str, secrets: list[str]) -> str:
    for s in secrets:
        if s and len(s) > 5:
            text = text.replace(s, "***")
    return text


def _http(method: str, url: str, *, headers: dict | None = None, body: Any = None,
          timeout=TIMEOUT, secrets: list[str] | None = None) -> requests.Response:
    secrets = secrets or []
    try:
        return requests.request(method, url, headers=headers, json=body, timeout=timeout)
    except requests.exceptions.ConnectionError:
        raise AIError(f"Не удалось подключиться к {_redact(url, secrets)}. "
                      "Проверьте адрес и что сервер запущен.", 502)
    except requests.exceptions.Timeout:
        raise AIError("Превышено время ожидания ответа модели.", 504)
    except requests.exceptions.RequestException as e:
        raise AIError("Ошибка запроса: " + _redact(str(e), secrets)[:300], 502)


def _error_text(r: requests.Response, secrets: list[str]) -> str:
    msg = ""
    try:
        data = r.json()
        err = data.get("error", data) if isinstance(data, dict) else data
        if isinstance(err, dict):
            msg = err.get("message") or err.get("detail") or json.dumps(err, ensure_ascii=False)
        else:
            msg = str(err)
    except ValueError:
        msg = r.text
    msg = _redact((msg or "").strip(), secrets)[:500]
    return f"HTTP {r.status_code}: {msg or r.reason}"


def _json(r: requests.Response) -> Any:
    try:
        return r.json()
    except ValueError:
        raise AIError("Сервер вернул не-JSON ответ: " + r.text[:200], 502)


def _dig(data: Any, path: str) -> Any:
    cur = data
    for part in [p for p in path.split(".") if p != ""]:
        if isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except (ValueError, IndexError):
                return None
        elif isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
        if cur is None:
            return None
    return cur


def _stringify(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for p in value:
            if isinstance(p, str):
                parts.append(p)
            elif isinstance(p, dict) and isinstance(p.get("text"), str):
                parts.append(p["text"])
        return "".join(parts)
    return ""


def _usage(prompt: int | None, completion: int | None, messages: list[dict], text: str) -> dict:
    if prompt is None and completion is None:
        p = sum(estimate_tokens(m.get("content", "")) + 4 for m in messages)
        c = estimate_tokens(text)
        return {"prompt": p, "completion": c, "total": p + c, "estimated": True}
    p, c = int(prompt or 0), int(completion or 0)
    return {"prompt": p, "completion": c, "total": p + c, "estimated": False}


# ------------------------------------------------------------------ OpenAI-compatible
def _openai_messages(messages: list[dict]) -> list[dict]:
    out = []
    for m in messages:
        imgs = m.get("images") or []
        if imgs and m["role"] == "user":
            parts: list[dict] = [{"type": "text", "text": m.get("content") or " "}]
            for im in imgs:
                parts.append({"type": "image_url", "image_url": {"url": f"data:{im['mime']};base64,{im['b64']}"}})
            out.append({"role": "user", "content": parts})
        else:
            out.append({"role": m["role"], "content": m.get("content", "")})
    return out


def _openai_base(cfg: dict) -> str:
    return (cfg.get("base_url") or "https://api.openai.com/v1").strip().rstrip("/")


def _openai_headers(cfg: dict) -> dict:
    h = {"Content-Type": "application/json"}
    key = (cfg.get("api_key") or "").strip()
    if key:
        h["Authorization"] = "Bearer " + key
    return h


def openai_chat(cfg: dict, messages: list[dict], opts: dict) -> dict:
    base = _openai_base(cfg)
    url = base if base.endswith("/chat/completions") else base + "/chat/completions"
    model = (cfg.get("model") or "").strip()
    if not model:
        raise AIError("В подключении не указана модель.", 400)
    key = (cfg.get("api_key") or "").strip()
    body: dict[str, Any] = {"model": model, "messages": _openai_messages(messages)}
    if opts.get("temperature") is not None:
        body["temperature"] = opts["temperature"]
    if int(opts.get("max_tokens") or 0) > 0:
        body["max_tokens"] = int(opts["max_tokens"])

    r = None
    for attempt in range(3):
        r = _http("POST", url, headers=_openai_headers(cfg), body=body, secrets=[key])
        if r.status_code == 400 and attempt < 2:
            low = r.text.lower()
            if "max_completion_tokens" in low and "max_tokens" in body:
                body["max_completion_tokens"] = body.pop("max_tokens")
                continue
            if "max_tokens" in low and "max_completion_tokens" in body:
                body["max_tokens"] = body.pop("max_completion_tokens")
                continue
            if "temperature" in low and "temperature" in body:
                body.pop("temperature")
                continue
        break
    assert r is not None
    if r.status_code >= 400:
        raise AIError(_error_text(r, [key]), 502 if r.status_code >= 500 else r.status_code)
    data = _json(r)
    choice = (data.get("choices") or [{}])[0] if isinstance(data, dict) else {}
    text = _stringify((choice.get("message") or {}).get("content")) or _stringify(choice.get("text"))
    u = data.get("usage") or {}
    return {
        "text": text.strip() or "(пустой ответ модели)",
        "usage": _usage(u.get("prompt_tokens"), u.get("completion_tokens"), messages, text),
        "model": data.get("model") or model,
    }


# ------------------------------------------------------------------ Ollama
def _ollama_base(cfg: dict) -> str:
    return (cfg.get("base_url") or "http://127.0.0.1:11434").strip().rstrip("/")


def ollama_chat(cfg: dict, messages: list[dict], opts: dict) -> dict:
    base = _ollama_base(cfg)
    model = (cfg.get("model") or "").strip()
    if not model:
        raise AIError("В подключении Ollama не указана модель.", 400)
    msgs = []
    for m in messages:
        item: dict[str, Any] = {"role": m["role"], "content": m.get("content", "")}
        if m.get("images"):
            item["images"] = [im["b64"] for im in m["images"]]
        msgs.append(item)
    options: dict[str, Any] = {}
    if opts.get("temperature") is not None:
        options["temperature"] = opts["temperature"]
    if int(opts.get("max_tokens") or 0) > 0:
        options["num_predict"] = int(opts["max_tokens"])
    body = {"model": model, "messages": msgs, "stream": False, "options": options}
    try:
        r = _http("POST", base + "/api/chat", headers={"Content-Type": "application/json"}, body=body)
    except AIError as e:
        if "Не удалось подключиться" in e.message:
            raise AIError(f"Ollama не отвечает по адресу {base}. Запустите Ollama и повторите.", 502)
        raise
    if r.status_code == 404:
        raise AIError(f"Модель «{model}» не найдена. Выполните в терминале: ollama pull {model}", 404)
    if r.status_code >= 400:
        raise AIError(_error_text(r, []), r.status_code)
    data = _json(r)
    text = ((data.get("message") or {}).get("content") or "").strip()
    return {
        "text": text or "(пустой ответ модели)",
        "usage": _usage(data.get("prompt_eval_count"), data.get("eval_count"), messages, text),
        "model": data.get("model") or model,
    }


# ------------------------------------------------------------------ Custom endpoint
def _parse_headers(raw: Any) -> dict:
    if isinstance(raw, dict):
        return {str(k): str(v) for k, v in raw.items()}
    raw = (raw or "").strip() if isinstance(raw, str) else ""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        data = {}
        for line in raw.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                data[k.strip()] = v.strip()
        return data
    if not isinstance(data, dict):
        raise AIError("Заголовки должны быть JSON-объектом: {\"Authorization\": \"Bearer ...\"}", 400)
    return {str(k): str(v) for k, v in data.items()}


def _fill(node: Any, ctx: dict) -> Any:
    if isinstance(node, str):
        if node == "$MESSAGES":
            return ctx["messages"]
        for token in ("$MODEL", "$PROMPT", "$SYSTEM"):
            if token in node:
                node = node.replace(token, str(ctx[token[1:].lower()]))
        return node
    if isinstance(node, list):
        return [_fill(x, ctx) for x in node]
    if isinstance(node, dict):
        return {k: _fill(v, ctx) for k, v in node.items()}
    return node


_AUTO_PATHS = (
    "choices.0.message.content", "choices.0.text", "message.content", "response", "text",
    "output", "content.0.text", "generated_text", "result", "answer", "data.0.text",
)


def custom_chat(cfg: dict, messages: list[dict], opts: dict) -> dict:
    url = (cfg.get("url") or "").strip()
    if not url:
        raise AIError("В Custom-подключении не указан URL.", 400)
    headers = {"Content-Type": "application/json"}
    headers.update(_parse_headers(cfg.get("headers")))
    model = (cfg.get("model") or "").strip()
    template = (cfg.get("body_template") or "").strip() or '{"model": "$MODEL", "messages": "$MESSAGES"}'
    try:
        tpl = json.loads(template)
    except ValueError:
        raise AIError("Шаблон тела запроса — некорректный JSON.", 400)
    system = "\n".join(m["content"] for m in messages if m["role"] == "system")
    last_user = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
    ctx = {"messages": _openai_messages(messages), "model": model, "prompt": last_user, "system": system}
    body = _fill(tpl, ctx)
    method = (cfg.get("method") or "POST").upper()
    secrets = [v.split(" ")[-1] for v in headers.values() if len(v) > 12]
    r = _http(method, url, headers=headers, body=body, secrets=secrets)
    if r.status_code >= 400:
        raise AIError(_error_text(r, secrets), r.status_code)
    data = _json(r)
    path = (cfg.get("response_path") or "").strip()
    text = ""
    if path:
        text = _stringify(_dig(data, path))
    else:
        for p in _AUTO_PATHS:
            text = _stringify(_dig(data, p))
            if text:
                break
    if not text:
        raise AIError("Не удалось найти текст ответа. Укажите «Путь к ответу» (например choices.0.message.content). "
                      "Ответ сервера: " + json.dumps(data, ensure_ascii=False)[:200], 502)
    return {"text": text.strip(), "usage": _usage(None, None, messages, text), "model": model or "custom"}


# ------------------------------------------------------------------ демо
def demo_chat(messages: list[dict], opts: dict) -> dict:
    last = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
    snippet = last.strip().replace("\n", " ")[:160]
    text = (
        "**Демо-режим Shotex.** Модель пока не подключена, поэтому я отвечаю заготовкой.\n\n"
        f"Вы написали: «{snippet}»\n\n"
        "Чтобы получать настоящие ответы: **Подключение** → добавьте профиль "
        "(OpenAI-compatible, Ollama или Custom) → «Сделать активным»."
    )
    if opts.get("workspace"):
        text += (
            "\n\nВ рабочем пространстве я умею создавать файлы. Вот пример — он появится справа:\n\n"
            "```file:demo/hello.txt\nПривет из Shotex!\nЭтот файл создан демо-ответом.\n```"
        )
    return {"text": text, "usage": _usage(None, None, messages, text), "model": "demo"}


# ------------------------------------------------------------------ главный вход
def chat(kind: str, cfg: dict, messages: list[dict], opts: dict) -> dict:
    if kind == "openai":
        return openai_chat(cfg, messages, opts)
    if kind == "ollama":
        return ollama_chat(cfg, messages, opts)
    if kind == "custom":
        return custom_chat(cfg, messages, opts)
    if kind == "demo":
        return demo_chat(messages, opts)
    if kind == "mcp":
        raise AIError("Профиль MCP/Bridge — это конфигурация инструментов, а не модель. "
                      "Сделайте активным подключение OpenAI-compatible, Ollama или Custom.", 400)
    raise AIError(f"Неизвестный тип подключения: {kind}", 400)


# ------------------------------------------------------------------ список моделей
def list_models(kind: str, cfg: dict) -> list[str]:
    if kind == "openai":
        key = (cfg.get("api_key") or "").strip()
        r = _http("GET", _openai_base(cfg) + "/models", headers=_openai_headers(cfg), timeout=(10, 30), secrets=[key])
        if r.status_code >= 400:
            raise AIError(_error_text(r, [key]), r.status_code)
        data = _json(r)
        items = data.get("data") if isinstance(data, dict) else data
        names = [i.get("id") for i in (items or []) if isinstance(i, dict) and i.get("id")]
        return sorted(names)
    if kind == "ollama":
        r = _http("GET", _ollama_base(cfg) + "/api/tags", timeout=(5, 20))
        if r.status_code >= 400:
            raise AIError(_error_text(r, []), r.status_code)
        data = _json(r)
        return sorted(m.get("name") for m in data.get("models", []) if m.get("name"))
    raise AIError("Список моделей доступен для OpenAI-compatible и Ollama.", 400)


# ------------------------------------------------------------------ тест соединения
def _read_line_with_timeout(proc: subprocess.Popen, timeout: float) -> str:
    box: list[str] = []

    def reader() -> None:
        try:
            box.append(proc.stdout.readline().decode("utf-8", "replace"))  # type: ignore[union-attr]
        except Exception:
            box.append("")

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    t.join(timeout)
    return box[0] if box else ""


_MCP_INIT = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {"protocolVersion": "2024-11-05", "capabilities": {},
               "clientInfo": {"name": "Shotex", "version": "1.0"}},
}


def _mcp_parse(text: str) -> dict | None:
    text = text.strip()
    if text.startswith("data:") or "\ndata:" in text:
        for line in text.splitlines():
            if line.startswith("data:"):
                text = line[5:].strip()
                break
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _test_mcp(cfg: dict) -> dict:
    transport = (cfg.get("transport") or "http").lower()
    t0 = time.time()
    if transport == "http":
        url = (cfg.get("url") or "").strip()
        if not url:
            return {"ok": False, "message": "Укажите URL MCP-сервера."}
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        headers.update(_parse_headers(cfg.get("headers")))
        r = _http("POST", url, headers=headers, body=_MCP_INIT, timeout=(8, 20))
        ms = int((time.time() - t0) * 1000)
        if r.status_code >= 400:
            return {"ok": False, "message": _error_text(r, []), "latency_ms": ms}
        data = _mcp_parse(r.text)
        info = ((data or {}).get("result") or {}).get("serverInfo") or {}
        if data and "result" in data:
            return {"ok": True, "latency_ms": ms,
                    "message": f"MCP-сервер ответил: {info.get('name', 'без имени')} {info.get('version', '')}".strip()}
        return {"ok": False, "latency_ms": ms, "message": "Сервер ответил, но не по протоколу MCP: " + r.text[:160]}

    # stdio
    command = (cfg.get("command") or "").strip()
    if not command:
        return {"ok": False, "message": "Укажите команду запуска (например npx)."}
    try:
        argv = [command] + shlex.split(cfg.get("args") or "", posix=(os.name != "nt"))
    except ValueError:
        return {"ok": False, "message": "Не удалось разобрать аргументы."}
    exe = shutil.which(argv[0])
    if not exe:
        return {"ok": False, "message": f"Команда «{argv[0]}» не найдена в PATH."}
    argv[0] = exe
    env = os.environ.copy()
    try:
        extra = json.loads(cfg.get("env") or "{}")
        if isinstance(extra, dict):
            env.update({str(k): str(v) for k, v in extra.items()})
    except ValueError:
        return {"ok": False, "message": "Переменные окружения должны быть JSON-объектом."}
    flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, env=env, creationflags=flags)
    except OSError as e:
        return {"ok": False, "message": f"Не удалось запустить процесс: {e}"}
    try:
        proc.stdin.write((json.dumps(_MCP_INIT) + "\n").encode("utf-8"))  # type: ignore[union-attr]
        proc.stdin.flush()  # type: ignore[union-attr]
        line = _read_line_with_timeout(proc, 12)
    except OSError:
        line = ""
    finally:
        try:
            proc.kill()
        except OSError:
            pass
    ms = int((time.time() - t0) * 1000)
    data = _mcp_parse(line) if line else None
    if data and "result" in data:
        info = (data["result"] or {}).get("serverInfo") or {}
        return {"ok": True, "latency_ms": ms, "message": f"MCP-процесс ответил: {info.get('name', 'без имени')}"}
    return {"ok": False, "latency_ms": ms,
            "message": "Процесс запущен, но не ответил на initialize за 12 секунд (проверьте команду и аргументы)."}


def test_connection(kind: str, cfg: dict) -> dict:
    t0 = time.time()
    try:
        if kind == "demo":
            return {"ok": True, "message": "Демо-режим работает без подключения.", "latency_ms": 0}
        if kind == "mcp":
            return _test_mcp(cfg)
        if kind in ("openai", "ollama"):
            try:
                models = list_models(kind, cfg)
            except AIError as e:
                if kind == "openai" and e.status in (404, 405):
                    models = None  # у сервера нет /models — проверим чатом
                else:
                    return {"ok": False, "message": e.message, "latency_ms": int((time.time() - t0) * 1000)}
            if models is not None:
                model = (cfg.get("model") or "").strip()
                msg = f"Соединение установлено. Доступно моделей: {len(models)}."
                if model and models and model not in models:
                    msg += f" Внимание: модели «{model}» нет в списке."
                return {"ok": True, "message": msg, "models": models[:200],
                        "latency_ms": int((time.time() - t0) * 1000)}
        # openai без /models и custom: пробный запрос
        res = chat(kind, cfg, [{"role": "user", "content": "Ответь одним словом: ок"}],
                   {"max_tokens": 16, "temperature": None})
        return {"ok": True, "message": "Модель ответила: " + res["text"][:80],
                "latency_ms": int((time.time() - t0) * 1000)}
    except AIError as e:
        return {"ok": False, "message": e.message, "latency_ms": int((time.time() - t0) * 1000)}
