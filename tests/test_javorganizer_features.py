"""Focused tests for configurable paths, model listing, and ThePornDB mapping."""
from __future__ import annotations

import importlib
import ast
import sys
import types
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import patch


PLUGIN = Path(__file__).resolve().parents[1] / "plugins.v3" / "javorganizer"
package = types.ModuleType("javorganizer")
package.__path__ = [str(PLUGIN)]
sys.modules["javorganizer"] = package
scrapers = types.ModuleType("javorganizer.scrapers")
scrapers.__path__ = [str(PLUGIN / "scrapers")]
sys.modules["javorganizer.scrapers"] = scrapers

models = importlib.import_module("javorganizer.models")
naming = importlib.import_module("javorganizer.naming")
router = importlib.import_module("javorganizer.router")
nfo = importlib.import_module("javorganizer.nfo")
theporndb = importlib.import_module("javorganizer.scrapers.theporndb")
fc2_official = importlib.import_module("javorganizer.scrapers.fc2_official")
translator = importlib.import_module("javorganizer.translator")
engine_module = importlib.import_module("javorganizer.scrapers.engine")


class Response:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class FeatureTests(unittest.TestCase):
    def test_form_has_cloud_only_model_button_and_ngi_fields(self):
        source = (PLUGIN / "__init__.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "JavOrganizer")
        method = next(node for node in cls.body if isinstance(node, ast.FunctionDef) and node.name == "get_form")
        scope = {
            "Any": Any, "Dict": Dict, "List": List, "Optional": Optional, "Tuple": Tuple,
            "WATERMARK_STYLES": [], "WATERMARK_FONTS": [], "list_custom_font_files": lambda: [],
            "DEFAULT_TARGET_ROOT": "/云下载", "DEFAULT_ROUTING_RULES": "",
            "DEFAULT_DIRECTORY_TEMPLATE": naming.DEFAULT_DIRECTORY_TEMPLATE,
            "DEFAULT_VIDEO_TEMPLATE": naming.DEFAULT_VIDEO_TEMPLATE,
            "DEFAULT_SUFFIX_TEMPLATE": naming.DEFAULT_SUFFIX_TEMPLATE,
            "DEFAULT_MEDIA_TITLE_TEMPLATE": naming.DEFAULT_MEDIA_TITLE_TEMPLATE,
            "CATEGORY_DEFAULTS": naming.CATEGORY_DEFAULTS,
            "MOSAIC_DEFAULTS": naming.MOSAIC_DEFAULTS,
            "DEFAULT_GEMINI_MODEL": translator.DEFAULT_GEMINI_MODEL,
        }
        exec(compile(ast.Module(body=[method], type_ignores=[]), str(PLUGIN / "__init__.py"), "exec"), scope)
        dummy = types.SimpleNamespace(_fetch_u115_dir_options=lambda: ["/云下载"], _fetch_qb_downloader_options=lambda: [])
        form, defaults = scope["get_form"](dummy)
        nodes = []
        def walk(value):
            if isinstance(value, dict):
                nodes.append(value)
                for child in value.values():
                    walk(child)
            elif isinstance(value, list):
                for child in value:
                    walk(child)
        walk(form)
        target = next(node for node in nodes if node.get("props", {}).get("model") == "target_115_root")
        self.assertEqual(target["props"]["items"], ["/云下载"])
        self.assertEqual(defaults["target_115_root"], "/云下载")
        self.assertTrue(any(node.get("text") == "读取当前 AI 模型列表" for node in nodes))
        self.assertTrue(any(node.get("props", {}).get("model") == "directory_template" for node in nodes))
        self.assertTrue(any(node.get("props", {}).get("model") == "theporndb_api_key" for node in nodes))
        self.assertTrue(any(node.get("props", {}).get("model") == "theporndb_fallback" for node in nodes))
        self.assertTrue(any(node.get("props", {}).get("model") == "fc2_official_fallback" for node in nodes))

    def test_ngi_path_and_custom_classification(self):
        parsed = models.ParsedFile(raw_name="/input/ABC-123-C.mp4", number="ABC-123", has_chinese_sub=True)
        meta = models.JavMetadata(number="ABC-123", title="标题", actors=[models.ActorInfo(name="演员")])
        config = {
            "directory_template": "{{ category }}/{{ number | split('-') | first }}/{{ number }}",
            "category_rules": "^ABC => 自定义",
            "video_template": "{{ first_actor }} {{ number }}",
        }
        folder, file = naming.build_named_paths(parsed, meta, config, "/云下载")
        self.assertEqual(folder, "/云下载/自定义/ABC/ABC-123")
        self.assertIn("演员 ABC-123-中字-有码.mp4", file)
        self.assertEqual(naming.media_title(parsed, meta, {}), "演员 ABC-123 标题")
        _, _, relative = router.build_target_paths(parsed, default_root="/云下载", meta=meta, naming=config, library_root="/云下载")
        self.assertEqual(relative, "自定义/ABC/ABC-123/演员 ABC-123-中字-有码.mp4")
        self.assertIn("<title>演员 ABC-123 标题</title>", nfo.build_nfo_xml(meta, parsed, "ABC-123", title_override=naming.media_title(parsed, meta, {})))

    def test_path_does_not_escape_root(self):
        parsed = models.ParsedFile(raw_name="ABC-123.mp4", number="ABC-123")
        folder, _ = naming.build_named_paths(parsed, None, {"directory_template": "../../{{ number }}/C:\\evil"}, "/云下载")
        self.assertTrue(folder.startswith("/云下载/"))
        self.assertNotIn("..", folder)

    def test_theporndb_uses_bearer_key_and_maps_details(self):
        class Client:
            def __init__(self):
                self.calls = []

            def get_json(self, url, headers=None):
                self.calls.append((url, headers))
                if "/jav?" in url:
                    return {"data": [{"id": "scene-id", "title": "ABC-123"}]}
                return {"data": {"title": "ABC-123 标题", "description": "简介", "date": "2026-01-02", "site": {"name": "片商"}, "performers": [{"name": "演员", "face": "https://example.com/face.jpg"}], "posters": {"large": "https://example.com/poster.jpg"}, "background": {"large": "https://example.com/fanart.jpg"}, "tags": [{"name": "剧情"}]}}

        client = Client()
        meta = theporndb.scrape(client, "ABC-123", "test-key")
        self.assertEqual(meta.title, "ABC-123 标题")
        self.assertEqual(meta.actors[0].name, "演员")
        self.assertEqual(meta.poster_url, "https://example.com/poster.jpg")
        self.assertEqual(client.calls[0][1]["Authorization"], "Bearer test-key")
        self.assertIsNone(theporndb.scrape(client, "ABC-123", ""))

    def test_theporndb_is_in_scraper_route(self):
        engine = engine_module.ScraperEngine.__new__(engine_module.ScraperEngine)
        engine.client = object()
        engine.theporndb_api_key = "key"
        engine.enabled_sources = engine_module.DEFAULT_SOURCES
        engine.theporndb_fallback = True
        engine.fc2_official_fallback = True
        self.assertEqual(engine._route_sources("censored")[0], "r18dev")
        self.assertEqual(engine._fallback_sources("fc2"), ["fc2_official", "theporndb"])
        self.assertEqual(engine._fallback_sources("censored"), ["theporndb"])
        with patch.object(theporndb, "scrape", return_value=models.JavMetadata(number="ABC-123", title="标题")) as scrape:
            self.assertEqual(engine._call_source_once("theporndb", "ABC-123").title, "标题")
            scrape.assert_called_once_with(engine.client, "ABC-123", "key")

    def test_fc2_official_maps_detail_fields_and_rejects_non_detail(self):
        from bs4 import BeautifulSoup

        html = '''<html><section class="items_article_wrapper">
          <div data-section="userInfo"><h3><span>FC2-PPV-1234567</span>测试标题</h3></div>
          <div class="items_article_headerInfo"><ul><li><a>卖家</a></li></ul></div>
          <div class="items_article_Releasedate"><p>2025/2/3</p></div>
          <p class="items_article_info">01:23:45</p>
          <section class="items_article_Contents">商品説明<p>测试简介</p></section>
          <ul class="items_article_SampleImagesArea"><li><a href="//example.com/cover.jpg">图</a></li></ul>
          <a class="tag tagTag">剧情</a>
          <script type="application/ld+json">{"aggregateRating":{"ratingValue":"4.5"}}</script>
        </section></html>'''

        class Client:
            def __init__(self, page):
                self.page = page
                self.urls = []

            def get_soup(self, url):
                self.urls.append(url)
                return BeautifulSoup(self.page, "html.parser")

        client = Client(html)
        meta = fc2_official.scrape(client, "FC2-PPV-1234567")
        self.assertEqual(client.urls, ["https://adult.contents.fc2.com/article/1234567/"])
        self.assertEqual(meta.title, "测试标题")
        self.assertEqual(meta.release_date, "2025-02-03")
        self.assertEqual(meta.runtime, 83)
        self.assertEqual(meta.plot, "测试简介")
        self.assertEqual(meta.cover_url, "https://example.com/cover.jpg")
        self.assertEqual(meta.sample_images, ["https://example.com/cover.jpg"])
        self.assertEqual(meta.rating, 4.5)
        self.assertIsNone(fc2_official.scrape(Client("<h3>登录</h3>"), "FC2-PPV-1234567"))
        self.assertIsNone(fc2_official.scrape(Client(html), "ABC-123"))

    def test_fallbacks_run_only_after_primary_sources_fail(self):
        engine = engine_module.ScraperEngine.__new__(engine_module.ScraperEngine)
        engine.enabled_sources = ["fc2", "javdb", "javbus"]
        engine.theporndb_api_key = "key"
        engine.theporndb_fallback = True
        engine.fc2_official_fallback = True
        parsed = models.ParsedFile(raw_name="FC2-PPV-1234567.mp4", number="FC2-PPV-1234567", category="fc2")
        calls = []
        def scrape(source, number):
            calls.append(source)
            return None if source in ("fc2", "javdb", "javbus") else models.JavMetadata(number=number, title=source, source=source)
        with patch.object(engine, "get_cached", return_value=None), patch.object(engine, "_call_source", side_effect=scrape), patch.object(engine, "_aggregate", side_effect=lambda number, category, results: models.JavMetadata(number=number, title=",".join(results))), patch.object(engine, "save_cache"):
            result = engine.scrape(parsed)
        self.assertEqual(calls, ["fc2", "javdb", "javbus", "fc2_official", "theporndb"])
        self.assertEqual(result.title, "fc2_official,theporndb")

        calls.clear()
        with patch.object(engine, "get_cached", return_value=None), patch.object(engine, "_call_source", side_effect=lambda source, number: calls.append(source) or models.JavMetadata(number=number, title=source)), patch.object(engine, "_aggregate", side_effect=lambda number, category, results: models.JavMetadata(number=number, title=",".join(results))), patch.object(engine, "save_cache"):
            engine.scrape(parsed)
        self.assertEqual(calls, ["fc2", "javdb", "javbus"])

        engine.fc2_official_fallback = False
        engine.theporndb_fallback = False
        self.assertEqual(engine._fallback_sources("fc2"), [])

    def test_model_lists_use_saved_provider_credentials(self):
        gemini = translator.Translator(provider="gemini", api_key="gem-key", use_mp_proxy=False)
        with patch.object(translator.requests, "get", return_value=Response({"models": [{"name": "models/gemini-new", "supportedGenerationMethods": ["generateContent"]}, {"name": "models/embedding", "supportedGenerationMethods": ["embedContent"]}]})) as request:
            self.assertEqual(gemini.list_models(), ["gemini-new"])
            self.assertEqual(request.call_args.kwargs["headers"]["x-goog-api-key"], "gem-key")
        openai = translator.Translator(provider="openai", api_key="open-key", base_url="https://example.com/v1", use_mp_proxy=False)
        with patch.object(translator.requests, "get", return_value=Response({"data": [{"id": "model-b"}, {"id": "model-a"}]})) as request:
            self.assertEqual(openai.list_models(), ["model-a", "model-b"])
            self.assertEqual(request.call_args.args[0], "https://example.com/v1/models")
            self.assertEqual(request.call_args.kwargs["headers"]["Authorization"], "Bearer open-key")


if __name__ == "__main__":
    unittest.main()
