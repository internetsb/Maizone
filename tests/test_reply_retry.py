"""Regression for #54, exercising reply_feed and the real Qzone reply parser offline."""

import asyncio
import importlib
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def reply_harness(monkeypatch, tmp_path):
    # Load the actual plugin modules without starting MaiBot or accessing cookies.
    package = ModuleType("maizone_reply_test")
    package.__path__ = [str(ROOT)]
    monkeypatch.setitem(sys.modules, package.__name__, package)
    utils = importlib.import_module(f"{package.__name__}.utils")
    qzone = importlib.import_module(f"{package.__name__}.qzone_api")
    state_file = tmp_path / "processed_list.json"
    monkeypatch.setattr(utils, "_processed_list_path", lambda: str(state_file))
    monkeypatch.setattr(utils, "_processed_list_cache", None)
    monkeypatch.setattr(utils, "_processed_list_lock", asyncio.Lock())
    monkeypatch.setattr(utils, "asyncio", SimpleNamespace(sleep=AsyncMock(), CancelledError=asyncio.CancelledError))
    llm = AsyncMock(return_value={"response": "测试回复"})
    context = SimpleNamespace(
        config=SimpleNamespace(
            auto_reply=SimpleNamespace(reply_number=1, prompt="{comment_content}"),
            plugin=SimpleNamespace(http_host="", http_port=0, napcat_token="", text_model="test"),
        ),
        ctx=SimpleNamespace(logger=Mock(), llm=SimpleNamespace(generate=llm), db=SimpleNamespace(get=AsyncMock(return_value=[]))),
        personality="", reply_style="",
    )
    monkeypatch.setattr(utils, "plugin_context", context)
    monkeypatch.setattr(utils, "renew_cookies", AsyncMock())
    api = qzone.QzoneAPI({"uin": "o00111111", "p_skey": "fixture"})
    feed = {"tid": "feed", "content": "测试", "images": [], "target_qq": "111111", "comments": [
        {"qq_account": "222222", "comment_tid": 7, "nickname": "fixture", "created_time": "", "content": "测试评论"}
    ]}
    monkeypatch.setattr(api, "get_list", AsyncMock(return_value=[feed]))
    monkeypatch.setattr(utils, "create_qzone_api", lambda: api)
    requests = []
    replies = []

    def respond(request):
        assert request.method == "POST"
        assert request.url == httpx.URL(api.COMMENT_URL, params={"g_tk": api.gtk2})
        requests.append(request)
        response = replies.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    client = httpx.AsyncClient
    monkeypatch.setattr(qzone.httpx, "AsyncClient", lambda *a, **kw: client(*a, **kw, transport=httpx.MockTransport(respond)))

    async def scan():
        return await utils.reply_feed()

    def cycle():
        # Reload the persisted data before each simulated scan, also covering restarts.
        utils._processed_list_cache = None
        utils._processed_list_lock = asyncio.Lock()
        return asyncio.run(scan())

    def marked():
        return json.loads(state_file.read_text(encoding="utf-8"))["feed"]

    return SimpleNamespace(llm=llm, requests=requests, replies=replies, cycle=cycle, marked=marked)


def accepted(code=0):
    return httpx.Response(200, text=f"<script>frameElement.callback({{code:{code}}});</script>")


def test_model_timeout_retries_after_recovery(reply_harness):
    h = reply_harness
    h.llm.side_effect = [TimeoutError("llm unavailable"), {"response": "测试回复"}]
    h.replies.append(accepted())
    assert h.cycle() == (True, "回复了0条新评论")
    assert len(h.requests) == 0
    assert h.marked() == []
    assert h.cycle() == (True, "回复了1条新评论")
    assert h.marked() == [7]
    assert h.cycle() == (True, "回复了0条新评论")
    assert h.llm.await_count == 2 and len(h.requests) == 1


def test_explicit_qzone_rejection_retries_after_recovery(reply_harness):
    h = reply_harness
    h.replies.extend([accepted(-1), accepted()])
    assert h.cycle() == (True, "回复了0条新评论")
    assert len(h.requests) == 1
    assert h.marked() == []
    assert h.cycle() == (True, "回复了1条新评论")
    assert h.marked() == [7]
    assert h.cycle() == (True, "回复了0条新评论")
    assert h.llm.await_count == 2 and len(h.requests) == 2


@pytest.mark.parametrize("uncertain", [
    httpx.ReadTimeout("response lost"),
    httpx.Response(502, text="Bad gateway"),
    httpx.Response(200, text="<html>unexpected response</html>"),
])
def test_uncertain_delivery_is_not_automatically_retried(reply_harness, uncertain):
    h = reply_harness
    h.replies.append(uncertain)
    assert h.cycle() == (True, "回复了0条新评论")
    assert h.marked() == [7]
    assert h.cycle() == (True, "回复了0条新评论")
    assert h.llm.await_count == 1 and len(h.requests) == 1


def test_confirmed_success_stays_processed(reply_harness):
    h = reply_harness
    h.replies.append(accepted())
    assert h.cycle() == (True, "回复了1条新评论")
    assert h.marked() == [7]
    assert h.cycle() == (True, "回复了0条新评论")
    assert h.llm.await_count == 1 and len(h.requests) == 1
