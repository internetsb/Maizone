"""Offline regression for #52, through the scheduled Qzone feed scan."""

import asyncio
import base64
import importlib
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from maibot_sdk.capabilities.llm import LLMCapability


ROOT = Path(__file__).resolve().parents[1]
AUTHOR = "222222"
PLACEHOLDER = "功能内测中，内容暂不支持查看。"
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a92kAAAAASUVORK5CYII="
GIF = "R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"


def desktop_feed(tid, text=""):
    return {
        "appid": 311,
        "uin": AUTHOR,
        "key": tid,
        "feedstime": "今天12:26",
        "html": f'<div class="f-info">{text}</div>'
                f'<div class="img-box"><img src="https://example.test/{tid}.png"></div>',
    }


@pytest.fixture
def scan(monkeypatch, tmp_path):
    package = ModuleType("maizone_scan_test")
    package.__path__ = [str(ROOT)]
    monkeypatch.setitem(sys.modules, package.__name__, package)
    utils = importlib.import_module(f"{package.__name__}.utils")
    qzone = importlib.import_module(f"{package.__name__}.qzone_api")
    tasks = importlib.import_module(f"{package.__name__}.tasks")
    vision = importlib.import_module(f"{package.__name__}.vision")
    state = SimpleNamespace(feeds=[], details=[], downloads=[], vlm=[], prompts=[], failure=None)
    state.descriptions = {}
    state.detail_payload = None
    state.messages = []
    state_file = tmp_path / "processed_list.json"
    state_file.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(utils, "_processed_list_path", lambda: str(state_file))
    monkeypatch.setattr(utils, "_processed_list_cache", None)
    monkeypatch.setattr(utils, "_processed_list_lock", asyncio.Lock())
    monkeypatch.setattr(utils, "_MAX_PROCESSED_FEEDS", 2)
    monkeypatch.setattr(utils, "renew_cookies", AsyncMock())
    monkeypatch.setattr(utils, "asyncio", SimpleNamespace(sleep=AsyncMock()))

    async def call_capability(capability, **payload):
        assert capability == "llm.generate"
        if payload["task_name"] == "vlm":
            state.vlm.append(payload["prompt"][0]["content"][1]["image_base64"])
            if state.failure == "vision":
                return {"success": False, "response": ""}
            return {"success": True, "response": state.descriptions.get(payload["prompt"][0]["content"][1]["image_base64"], "一张测试图")}
        assert payload["task_name"] == "test"
        state.prompts.append(payload["prompt"])
        return {"success": True, "response": "测试评论"}

    llm = LLMCapability(SimpleNamespace(call_capability=call_capability))
    logger = Mock()
    plugin = SimpleNamespace(
        config=SimpleNamespace(
            auto_read=SimpleNamespace(interval=1, silent_duration=""),
            auto_reply=SimpleNamespace(enable_auto_reply=False, reply_number=10, prompt="{content}"),
            authority=SimpleNamespace(
                auto_read_authority_type="blacklist", auto_read_whitelist=[], auto_read_blacklist=[],
            ),
            plugin=SimpleNamespace(http_host="", http_port=0, napcat_token="", text_model="test"),
            read=SimpleNamespace(
                like_probability=1, comment_probability=1, allow_skip_comment=False, read_number=10,
                prompt="{content}", rt_prompt="{content} {rt_con}",
            ),
        ),
        ctx=SimpleNamespace(logger=logger, llm=llm, db=SimpleNamespace(get=AsyncMock(return_value=[]))),
        personality="", reply_style="",
    )
    monkeypatch.setattr(utils, "plugin_context", plugin)
    monkeypatch.setattr(tasks, "logger", logger)
    api = qzone.QzoneAPI({"uin": "o00111111", "p_skey": "fixture"})
    monkeypatch.setattr(utils, "create_qzone_api", lambda: api)
    state.comment = AsyncMock(return_value=True)
    state.like = AsyncMock(return_value=True)
    state.reply = AsyncMock(return_value=True)
    monkeypatch.setattr(api, "reply", state.reply)
    monkeypatch.setattr(api, "comment", state.comment)
    monkeypatch.setattr(api, "like", state.like)

    def respond(request):
        assert request.method == "GET"
        if request.url.path.endswith("emotion_cgi_msglist_v6"):
            return httpx.Response(200, json={"code": 0, "msglist": state.messages})
        if request.url.path.endswith("feeds3_html_more"):
            return httpx.Response(200, json={"code": 0, "data": {"data": state.feeds}})
        if request.url.path.endswith("emotion_cgi_msgdetail_v6"):
            tid = request.url.params["tid"]
            state.details.append(tid)
            assert request.url.params["uin"] == AUTHOR
            if state.failure == "detail":
                return httpx.Response(503)
            return httpx.Response(200, json=state.detail_payload or {
                "code": 0, "uin": AUTHOR, "tid": tid, "pic": [{"url1": f"https://example.test/{tid}.png"}],
            })
        assert request.url.host == "example.test"
        state.downloads.append(request.url.path)
        if state.failure == "download":
            return httpx.Response(503)
        return httpx.Response(200, content=base64.b64decode(PNG if request.url.path == "/7.png" else GIF))

    client = httpx.AsyncClient
    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(qzone.httpx, "AsyncClient", lambda *a, **kw: client(*a, **kw, transport=transport))

    def cycle():
        # Reload persisted IDs and clear the vision cache as on a process restart.
        utils._processed_list_cache = None
        qzone.set_image_manager(vision.SDKImageManager(llm))
        monitor = tasks.FeedMonitor(plugin)
        monitor.is_running = True

        async def sleep(delay):
            assert delay == 60
            monitor.is_running = False

        monkeypatch.setattr(tasks, "asyncio", SimpleNamespace(sleep=sleep, CancelledError=asyncio.CancelledError))
        asyncio.run(monitor._monitor_loop())
        logger.error.assert_not_called()

    def read():
        qzone.set_image_manager(vision.SDKImageManager(llm))
        return asyncio.run(utils.read_feed(AUTHOR))

    def reply():
        qzone.set_image_manager(vision.SDKImageManager(llm))
        return asyncio.run(utils.reply_feed())

    state.plugin = plugin
    state.reply_cycle = reply
    state.read = read
    state.cycle = cycle
    state.state_file = state_file
    return state


def test_scan_skips_processed_media_and_refreshes_lru_after_restart(scan):
    scan.state_file.write_text('{"7": [91], "older": []}', encoding="utf-8")
    scan.feeds = [desktop_feed(7, "已读"), desktop_feed("new", "新说说")]

    scan.cycle()
    scan.cycle()

    assert (len(scan.downloads), len(scan.vlm)) == (1, 1)
    assert (scan.downloads, scan.vlm) == (["/new.png"], [GIF])
    assert json.loads(scan.state_file.read_text(encoding="utf-8")) == {"7": [91], "new": []}
    assert scan.prompts == ["新说说\n[图片描述：一张测试图]"]
    scan.comment.assert_awaited_once_with("new", AUTHOR, "测试评论")
    scan.like.assert_awaited_once_with("new", AUTHOR)


def test_scan_skips_detail_and_media_for_processed_placeholder(scan):
    scan.state_file.write_text('{"quoted": []}', encoding="utf-8")
    scan.feeds = [desktop_feed("quoted", PLACEHOLDER)]

    scan.cycle()

    assert (len(scan.details), len(scan.downloads), len(scan.vlm)) == (0, 0, 0)
    scan.comment.assert_not_awaited()
    scan.like.assert_not_awaited()


@pytest.mark.parametrize(
    ("failure", "counts_after_failure"),
    [("detail", (1, 0, 0)), ("download", (1, 1, 0)), ("vision", (1, 1, 1))],
)
def test_scan_retries_unreadable_new_feed(scan, failure, counts_after_failure):
    scan.feeds = [desktop_feed("retry", PLACEHOLDER)]
    scan.failure = failure

    scan.cycle()
    assert json.loads(scan.state_file.read_text(encoding="utf-8")) == {}
    assert (len(scan.details), len(scan.downloads), len(scan.vlm)) == counts_after_failure
    scan.comment.assert_not_awaited()
    scan.like.assert_not_awaited()

    scan.failure = None
    scan.cycle()
    assert json.loads(scan.state_file.read_text(encoding="utf-8")) == {"retry": []}
    assert (len(scan.details), len(scan.downloads), len(scan.vlm)) == tuple(n + 1 for n in counts_after_failure)
    assert scan.prompts == ["[图片描述：一张测试图]"]
    scan.comment.assert_awaited_once_with("retry", AUTHOR, "测试评论")
    scan.like.assert_awaited_once_with("retry", AUTHOR)


def test_monitor_separates_unknown_root_and_original_media_in_real_prompt(scan):
    scan.feeds = [desktop_feed("7", PLACEHOLDER)]
    scan.detail_payload = {"code": 0, "uin": AUTHOR, "tid": "7", "content": "转发者正文",
                           "pic": [{"url1": "https://example.test/7.png"}],
                           "rt_con": {"content": "原作者正文", "pic": [{"url1": "https://example.test/original.png"}]}}
    scan.descriptions = {PNG: "根配图", GIF: "原作者配图"}
    scan.cycle()
    assert scan.prompts == ["转发者正文 原作者正文\n[图片描述：原作者配图]\n来源未明确的配图：\n[图片描述：根配图]"]


def test_read_feed_separates_unknown_root_and_repost_images_through_sdk(scan):
    scan.messages = [{"tid": "7", "content": "转发者正文",
                      "pic": [{"url1": "https://example.test/7.png"}],
                      "rt_con": {"content": "原作者正文", "pic": [{"url1": "https://example.test/original.png"}]}}]
    scan.descriptions = {PNG: "根配图", GIF: "原作者配图"}
    assert scan.read()[0]
    assert scan.prompts == ["转发者正文 原作者正文\n[图片描述：原作者配图]\n来源未明确的配图：\n[图片描述：根配图]"]
    assert scan.downloads == ["/7.png", "/original.png"]


def test_read_feed_image_only_repost_uses_repost_prompt(scan):
    scan.messages = [{"tid": "7", "content": "", "rt_con": {"content": "", "pic": [{"url1": "https://example.test/7.png"}]}}]
    scan.descriptions = {PNG: "原作者配图"}
    assert scan.read()[0]
    assert scan.prompts == [" [图片描述：原作者配图]"]


def test_monitor_ambiguous_repost_image_is_neutral(scan):
    scan.feeds = [{"appid": 311, "uin": AUTHOR, "key": "7", "feedstime": "今天",
                   "html": '<div class="f-info">转发者正文</div><div class="txt-box">原作者：原作者正文</div><div class="img-box"><img src="https://example.test/7.png"></div>'}]
    scan.descriptions = {PNG: "未知来源配图"}
    scan.cycle()
    assert scan.prompts == ["转发者正文 原作者正文\n来源未明确的配图：\n[图片描述：未知来源配图]"]


def test_reply_feed_preserves_repost_media_in_sdk_prompt(scan):
    scan.messages = [{"tid": "7", "content": "转发者正文",
        "pic": [{"url1": "https://example.test/7.png"}],
        "rt_con": {"content": "原作者正文", "pic": [{"url1": "https://example.test/original.png"}]},
        "commentlist": [{"uin": AUTHOR, "tid": 23, "name": "评论者", "content": "评论"}]}]
    scan.descriptions = {PNG: "根配图", GIF: "原作者配图"}
    assert scan.reply_cycle()[0]
    assert scan.prompts == ["转发者正文\n转发内容：\n原作者正文\n[图片描述：原作者配图]\n来源未明确的配图：\n[图片描述：根配图]"]


def test_monitor_nested_quote_keeps_own_text_and_quote_image_separate(scan):
    scan.feeds = [{"appid": 311, "uin": AUTHOR, "key": "7", "feedstime": "今天",
        "html": '<div class="f-info">转发者正文<div class="txt-box">原作者：原作者正文<div class="img-box"><img src="https://example.test/7.png"></div></div></div>'}]
    scan.descriptions = {PNG: "原作者配图"}
    scan.cycle()
    assert scan.prompts == ["转发者正文 原作者正文\n[图片描述：原作者配图]"]


def test_duplicate_url_with_conflicting_sources_is_neutral_and_downloaded_once(scan):
    image = {"url1": "https://example.test/7.png"}
    scan.messages = [{"tid": "7", "content": "转发者正文", "pic": [image],
        "rt_con": {"content": "原作者正文", "pic": [image]}}]
    scan.descriptions = {PNG: "共享配图"}
    assert scan.read()[0]
    assert scan.downloads == ["/7.png"]
    assert scan.prompts == ["转发者正文 原作者正文\n来源未明确的配图：\n[图片描述：共享配图]"]


@pytest.mark.parametrize("repost", [{}, {"content": ""}, {"content": "   "}])
def test_read_empty_repost_placeholder_uses_normal_prompt(scan, repost):
    scan.plugin.config.read.prompt = "普通：{content}"
    scan.plugin.config.read.rt_prompt = "转发：{content}|{rt_con}"
    scan.messages = [{"tid": "7", "content": "普通正文", "pic": [{"url1": "https://example.test/7.png"}], "rt_con": repost}]
    scan.descriptions = {PNG: "普通配图"}
    assert scan.read()[0]
    assert scan.prompts == ["普通：普通正文\n[图片描述：普通配图]"]


def test_read_repost_root_only_image_is_neutral(scan):
    scan.plugin.config.read.prompt = "普通：{content}"
    scan.plugin.config.read.rt_prompt = "转发：{content}|{rt_con}"
    scan.messages = [{"tid": "7", "content": "转发者正文", "pic": [{"url1": "https://example.test/7.png"}],
                      "rt_con": {"content": "原作者正文"}}]
    scan.descriptions = {PNG: "来源未定图片"}
    assert scan.read()[0]
    assert scan.prompts == ["转发：转发者正文|原作者正文\n来源未明确的配图：\n[图片描述：来源未定图片]"]


def test_monitor_detail_root_only_repost_image_is_neutral(scan):
    scan.plugin.config.read.prompt = "普通：{content}"
    scan.plugin.config.read.rt_prompt = "转发：{content}|{rt_con}"
    scan.feeds = [desktop_feed("7", PLACEHOLDER)]
    scan.detail_payload = {"code": 0, "uin": AUTHOR, "tid": "7", "content": "转发者正文",
                           "pic": [{"url1": "https://example.test/7.png"}], "rt_con": {"content": "原作者正文"}}
    scan.descriptions = {PNG: "来源未定图片"}
    scan.cycle()
    assert scan.prompts == ["转发：转发者正文|原作者正文\n来源未明确的配图：\n[图片描述：来源未定图片]"]


def test_monitor_detail_empty_repost_placeholder_is_normal(scan):
    scan.plugin.config.read.prompt = "普通：{content}"
    scan.plugin.config.read.rt_prompt = "转发：{content}|{rt_con}"
    scan.feeds = [desktop_feed("7", PLACEHOLDER)]
    scan.detail_payload = {"code": 0, "uin": AUTHOR, "tid": "7", "content": "普通正文",
                           "pic": [{"url1": "https://example.test/7.png"}], "rt_con": {"content": ""}}
    scan.descriptions = {PNG: "普通配图"}
    scan.cycle()
    assert scan.prompts == ["普通：普通正文\n[图片描述：普通配图]"]


@pytest.mark.parametrize("repost", [
    {"content": "", "pic": [{"url1": "https://example.test/7.png"}]},
    {"content": "", "uin": "333333", "tid": "original-feed"},
])
def test_empty_text_with_repost_evidence_uses_repost_prompt(scan, repost):
    scan.plugin.config.read.prompt = "普通：{content}"
    scan.plugin.config.read.rt_prompt = "转发：{content}|{rt_con}"
    scan.messages = [{"tid": "7", "content": "转发者正文", "rt_con": repost}]
    scan.descriptions = {PNG: "原作者配图"}
    assert scan.read()[0]
    expected = "转发：转发者正文|"
    if repost.get("pic"):
        expected += "[图片描述：原作者配图]"
    assert scan.prompts == [expected]
