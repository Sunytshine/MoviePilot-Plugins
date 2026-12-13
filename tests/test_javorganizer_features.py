"""Focused tests for configurable paths, model listing, and ThePornDB mapping."""
from __future__ import annotations

import importlib
import ast
import hashlib
import hmac
import json
import time
import sys
import types
import unittest
from io import BytesIO
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from threading import Lock
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote, urlsplit
from unittest.mock import Mock, patch
from xml.etree import ElementTree
from zipfile import ZipFile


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
ed2k = importlib.import_module("javorganizer.ed2k")
qbspace = importlib.import_module("javorganizer.qbspace")
parser = importlib.import_module("javorganizer.parser")
mteam = importlib.import_module("javorganizer.mteam")
file_filter = importlib.import_module("javorganizer.file_filter")
cloud115 = importlib.import_module("javorganizer.cloud115")
download_status = importlib.import_module("javorganizer.download_status")


class DownloadStatusTests(unittest.TestCase):
    def test_qb_poll_handles_new_completed_file_only_after_qb_and_size_agree(self):
        source = ast.parse((PLUGIN / "__init__.py").read_text(encoding="utf8"))
        methods = next(n for n in source.body if getattr(n, "name", "") == "JavOrganizer").body
        poll = next(n for n in methods if getattr(n, "name", "") == "run_stranded_rescue")
        namespace = {
            "Any": Any, "Dict": Dict, "threading": types.SimpleNamespace(Lock=Lock), "time": time, "logger": Mock(),
            "scan_completed_videos": download_status.scan_completed_videos, "verified_size": download_status.verified_size,
            "within": ed2k.within, "parse_file": parser.parse_file,
        }
        exec(compile(ast.Module(body=[poll], type_ignores=[]), "<test qb poll>", "exec"), namespace)
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            names = ["SSPD-149.mp4", "ABF-399.mp4", "SIVR-530.mp4", "JUR-876.mp4", "NMSL-036.mp4"]
            for name in names:
                (root / name).write_bytes(b"data")
            def torrent(i, **status):
                return {"hash": str(i), "save_path": str(root), "content_path": str(root / names[i]),
                        "progress": 1.0, "amount_left": 0, "completion_on": int(time.time()), **status}

            qb = Mock()
            qb.get_completed_torrents.return_value = [
                torrent(0), torrent(1), torrent(2, state="checkingUP"), torrent(3), torrent(4),
            ]
            qb.get_completed_torrents.return_value[4]["amount_left"] = 1
            qb.get_files.side_effect = lambda h: [{"name": names[int(h)], "size": 5 if h == "1" else 4,
                                                   "progress": 0.9 if h == "3" else 1.0}]
            process = Mock(return_value={"success": True, "number": "SSPD-149"})
            settled = Mock(side_effect=lambda p, min_age_sec: min_age_sec == 0)
            fake = types.SimpleNamespace(
                _enabled=True, _scraper=True, _translator=True, _rescue_lock=Lock(), _rescue_inflight=set(),
                _file_filter=file_filter.FileFilter({"file_min_size_mb": 0}), _done_video_keys=set,
                _get_qb_services=lambda **kwargs: [("qB", qb)], _ed2k_watch_roots=lambda: (root,),
                _is_in_local_watch=lambda p: True, _matches_local_file=lambda f: f.is_file(),
                _is_file_settled=settled, _organize_key=lambda p: (p.number, p.part_suffix),
                _direct_transfer_local_file=process,
            )
            summary = namespace["run_stranded_rescue"](fake)
            process.assert_called_once_with(root / names[0], expected_size=4)
            settled.assert_called_once_with(root / names[0], min_age_sec=0)
            self.assertEqual((summary["processed"], summary["unavailable"]), (1, 1))

    def test_plain_local_scan_reserves_incomplete_qb_files_and_pauses_on_read_error(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            qb = Mock()
            content = root / "partly-downloaded"
            qb.get_torrents.return_value = ([{"save_path": str(root), "content_path": str(content),
                                             "progress": 0.4}], False)
            paths, warnings = download_status.qb_owned_paths([("qB", qb)], (root,))
            self.assertEqual(paths, {content})
            self.assertFalse(warnings)
            qb.get_torrents.return_value = ([], True)
            _, warnings = download_status.qb_owned_paths([("qB", qb)], (root,))
            self.assertTrue(warnings)

    def test_reports_exact_file_history_ed2k_and_active_stage(self):
        import sqlite3
        from contextlib import closing

        with TemporaryDirectory() as tmp:
            parent = Path(tmp).resolve()
            root = parent / "downloads"
            root.mkdir()
            names = ["SSPD-149-LTX.mp4", "SIVR-530-1-LTX.mp4", "SIVR-530-2-LTX.mp4",
                     "JUR-876.mp4", "NMSL-036.mp4", "SSIS-816.mp4", "ABF-399.mp4", "clip.mp4"]
            for name in names:
                (root / name).write_bytes(b"data")
            history_db = parent / "history.db"
            with closing(sqlite3.connect(history_db)) as conn, conn:
                conn.execute("""CREATE TABLE organize_history (id INTEGER PRIMARY KEY, entry_type TEXT, number TEXT,
                             src_path TEXT, dest_path TEXT, status TEXT, message TEXT, created_at TEXT)""")
                conn.executemany("INSERT INTO organize_history VALUES (NULL, 'qB整理', ?, ?, ?, ?, ?, '2026-12-03')", [
                    ("SSPD-149", str(root / names[0]), "/library/SSPD-149.mp4", "成功", ""),
                    ("SIVR-530", str(root / "different.mp4"), "/library/SIVR-530-CD1.mp4", "成功", ""),
                    ("NMSL-036", str(root / names[4]), "", "失败", "无法创建 115 目录"),
                ])
            ed2k_db = parent / "ed2k.db"
            ed2k.Ed2kLibrary(ed2k_db)
            with closing(sqlite3.connect(ed2k_db)) as conn, conn:
                conn.execute("INSERT INTO organized_qb_files VALUES (?, ?, ?, ?, ?)",
                             ("qB", "hash", names[0], str(root / names[0]), 4))
            qb = Mock()
            qb.get_completed_torrents.return_value = [
                {"hash": "hash", "save_path": str(root), "progress": 1, "tags": "JavOrganizer"},
                {"hash": "outside", "save_path": str(parent / "container-path"), "progress": 1, "tags": "JavOrganizer"},
                {"hash": "unrelated", "save_path": str(parent / "other"), "progress": 1},
            ]
            qb.get_files.side_effect = lambda h: (
                [{"name": name, "size": 4, "progress": 0.9 if name == names[5] else 1}
                 for name in names + ["../unsafe.mp4"]] if h == "hash" else
                [{"name": "ABP-123.mp4", "size": 4, "progress": 1}]
            )
            result = download_status.collect_download_status(
                [("qB", qb)], (root,), history_db, ed2k_db,
                file_filter.FileFilter({"file_min_size_mb": 0, "file_name_blacklist": ["ABF-399"]}),
                {str(root / names[3]): ("uploading", "正在上传正片到 115")},
            )
            rows = {row["name"]: row for row in result["rows"]}
            self.assertEqual({name: row["status"] for name, row in rows.items()}, {
                names[0]: "organized", names[1]: "duplicate", names[2]: "pending",
                names[3]: "uploading", names[4]: "failed", names[6]: "filtered",
                names[7]: "unrecognized", "ABP-123.mp4": "not_visible",
            })
            self.assertTrue(rows[names[0]]["ed2k"])
            self.assertFalse(rows[names[1]]["ed2k"])
            self.assertEqual(rows[names[4]]["detail"], "无法创建 115 目录")
            self.assertEqual(qb.get_files.call_count, 2)


class Response:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class FeatureTests(unittest.TestCase):
    def test_wide_single_scene_cover_uses_center_crop(self):
        source = ast.parse((PLUGIN / "artwork.py").read_text(encoding="utf8"))
        function = next(node for node in source.body if isinstance(node, ast.FunctionDef) and node.name == "crop_poster_from_cover")
        scope = {"Image": types.SimpleNamespace(Image=object)}
        exec(compile(ast.Module(body=[function], type_ignores=[]), "<crop test>", "exec"), scope)
        class Cover:
            size = (1920, 1080)
            def crop(self, box):
                return box
            def copy(self):
                return self
        crop_box = scope["crop_poster_from_cover"](Cover())
        self.assertEqual(crop_box, (595, 0, 1324, 1080))

    def test_domestic_episode_numbers_and_new_prefixes(self):
        cases = {
            "RS-012 EP1.mp4": ("RS-012-EP1", "domestic"),
            "HPP_030_AV2.mkv": ("HPP-030-AV2", "domestic"),
            "RATW-001.mp4": ("RATW-001", "domestic"),
            "MTVQ23-EP1.mp4": ("MTVQ-23-EP1", "domestic"),
        }
        for name, expected in cases.items():
            parsed = parser.extract_number(name)
            self.assertEqual(parsed, expected)

    def test_new_scrapers_are_late_fallback_sources(self):
        engine = engine_module.ScraperEngine.__new__(engine_module.ScraperEngine)
        engine.enabled_sources = list(engine_module.DEFAULT_SOURCES)
        self.assertEqual(
            engine._route_sources("amateur")[:5],
            ["jav321", "mgstage", "avbase", "javdb", "javmenu"],
        )
        japanese = models.JavMetadata(number="RS-012", title="テスト", source="javmenu", category="domestic")
        self.assertTrue(engine_module._is_japanese_collision_for_domestic(japanese))

    def test_form_has_cloud_only_model_button_and_ngi_fields(self):
        source = (PLUGIN / "__init__.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "JavOrganizer")
        method = next(node for node in cls.body if isinstance(node, ast.FunctionDef) and node.name == "get_form")
        scope = {
            "json": json,
            "Any": Any, "Dict": Dict, "List": List, "Optional": Optional, "Tuple": Tuple,
            "WATERMARK_STYLES": [], "WATERMARK_FONTS": [], "list_custom_font_files": lambda: [],
            "DEFAULT_TARGET_ROOT": "/云下载",
            "DEFAULT_DIRECTORY_TEMPLATE": naming.DEFAULT_DIRECTORY_TEMPLATE,
            "DEFAULT_VIDEO_TEMPLATE": naming.DEFAULT_VIDEO_TEMPLATE,
            "DEFAULT_SUFFIX_TEMPLATE": naming.DEFAULT_SUFFIX_TEMPLATE,
            "DEFAULT_MEDIA_TITLE_TEMPLATE": naming.DEFAULT_MEDIA_TITLE_TEMPLATE,
            "CATEGORY_DEFAULTS": naming.CATEGORY_DEFAULTS,
            "MOSAIC_DEFAULTS": naming.MOSAIC_DEFAULTS,
            "DEFAULT_GEMINI_MODEL": translator.DEFAULT_GEMINI_MODEL,
            "FILE_FILTER_DEFAULTS": file_filter.FILE_FILTER_DEFAULTS,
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
        self.assertEqual(target["component"], "VCombobox")
        self.assertEqual(target["props"]["label"], "媒体库目录")
        self.assertFalse(defaults["qb_ed2k_enabled"])
        self.assertNotIn("routing_rules", defaults)
        self.assertNotIn("preserve_suffix", defaults)
        self.assertFalse(any(node.get("props", {}).get("model") in {"routing_rules", "preserve_suffix"} for node in nodes))
        self.assertEqual(defaults["target_115_root"], "/云下载")
        self.assertTrue(any(node.get("text") == "读取当前 AI 模型列表" for node in nodes))
        self.assertTrue(any(node.get("props", {}).get("model") == "directory_template" for node in nodes))
        self.assertTrue(any(node.get("props", {}).get("model") == "theporndb_api_key" for node in nodes))
        self.assertTrue(any(node.get("props", {}).get("model") == "theporndb_fallback" for node in nodes))
        self.assertTrue(any(node.get("props", {}).get("model") == "fc2_official_fallback" for node in nodes))
        self.assertEqual(defaults["file_min_size_mb"], 100)
        self.assertTrue(any(node.get("props", {}).get("model") == "file_name_blacklist" for node in nodes))
        self.assertFalse(any(node.get("text") == "下载月度 ED2K Excel" for node in nodes))
        self.assertFalse(any(node.get("props", {}).get("model") == "qb_space_message" for node in nodes))
        self.assertFalse(any(node.get("text") == "读取 qB 剩余空间" for node in nodes))
        minimum = next(node for node in nodes if node.get("props", {}).get("model") == "mteam_min_free_gb")
        label = next(node for node in nodes if node.get("text") == "qB 最低保留空间")
        self.assertEqual(label["props"]["for"], minimum["props"]["id"])
        self.assertEqual(minimum["props"]["suffix"], "GiB")

    def test_file_filter_size_extensions_blacklist_and_recognition(self):
        rules = file_filter.FileFilter({"file_extensions": [".MP4", "strm"], "file_name_blacklist": ["Sample"],
                                        "file_name_noise": ["AD-999", r"r:\[推广\d+\]", "r:("],
                                        "file_crack_keywords": ["modelx"], "file_ltx_keywords": ["modely"]})
        size = 100 * file_filter.MIB
        self.assertFalse(rules.accepts("ABC-123.MP4", size - 1))
        self.assertTrue(rules.accepts("ABC-123.MP4", size))
        self.assertTrue(rules.accepts("ABC-123.strm", 20))
        self.assertFalse(rules.accepts("ABC-123.mkv", size))
        self.assertFalse(rules.accepts("ABC-123-SAMPLE.mp4", size))
        name = "AD-999[推广8]-ABC-123_2-1080p.mp4"
        video = parser.parse_file(f"C:/MoDeLx/MODELY/{name}", file_filter=rules)
        self.assertEqual((video.number, video.part_suffix, video.raw_name), ("ABC-123", "-CD2", name))
        self.assertTrue(video.is_ltx)
        self.assertTrue(parser.parse_file(f"/modelx/sub/{name}", file_filter=rules).is_cracked)
        self.assertTrue(parser.parse_file("ABC-123-JASNA.mp4", file_filter=file_filter.FileFilter({"file_ltx_keywords": []})).is_ltx)
        self.assertTrue(file_filter.FileFilter({"file_min_size_mb": 0}).accepts("ABC-123.mp4", 42))
        self.assertFalse(file_filter.FileFilter({"file_extensions": []}).accepts("ABC-123.mp4", size))

    def test_cloud_watch_filters_top_and_nested_files_without_mutating_storage(self):
        def item(path, kind="file", size=101 * file_filter.MIB):
            return types.SimpleNamespace(path=path, name=path.rsplit("/", 1)[-1], type=kind, size=size, fileid=None)

        root, nested = item("/incoming", "dir"), item("/incoming/ABC-555", "dir")
        entries = {root.path: [item("/incoming/ABC-123-sample.mp4"), item("/incoming/ABC-124.mp4", size=42), nested],
                   nested.path: [item("/incoming/ABC-555/movie.mp4"), item("/incoming/ABC-555/other.mkv")]}
        storage = Mock(get_item=lambda req: root, list_files=lambda d, **_: entries[d.path])
        schema = types.SimpleNamespace(FileItem=lambda **kw: types.SimpleNamespace(**kw))
        rules = file_filter.FileFilter({"file_extensions": ["mp4"], "file_name_blacklist": ["sample"]})
        with TemporaryDirectory() as tmp, patch.dict(sys.modules, {"app.schemas": schema}), patch.object(cloud115.time, "sleep"):
            watcher = cloud115.Cloud115Watcher(Path(tmp) / "cloud.db")
            found = watcher.scan_watch_dirs(storage, [root.path], [], rules)
        self.assertEqual([video.path for video, *_ in found], ["/incoming/ABC-555/movie.mp4"])
        self.assertFalse(storage.delete.called)

    def test_ed2k_data_page_download_binds_grant_to_one_month_and_expiry(self):
        from html import escape
        from html.parser import HTMLParser

        class ReportForm(HTMLParser):
            def __init__(self, markup):
                super().__init__()
                self.tags = {}
                self.feed(markup)

            def handle_starttag(self, tag, attrs):
                self.tags.setdefault(tag, []).append(dict(attrs))

        tree = ast.parse((PLUGIN / "__init__.py").read_text(encoding="utf-8"))
        original = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "JavOrganizer")
        names = {"_ed2k_page_signature", "api_ed2k_page_download", "_ed2k_page_card", "api_ed2k_export"}
        original.bases = []
        original.body = [node for node in original.body if getattr(node, "name", "") in names]
        scope = {"hashlib": hashlib, "hmac": hmac, "time": time, "quote": quote, "html_escape": escape,
                 "Ed2kLibrary": ed2k.Ed2kLibrary,
                 "Response": lambda content, **kwargs: types.SimpleNamespace(content=content, **kwargs)}
        exec(compile(ast.Module(body=[original], type_ignores=[]), str(PLUGIN / "__init__.py"), "exec"), scope)
        plugin = scope["JavOrganizer"]()
        plugin._ed2k_month = lambda: "2026-12"
        plugin._ed2k_download_secret = b"fixture-secret"
        with TemporaryDirectory() as tmp:
            plugin._data_dir = Path(tmp)
            plugin._ed2k = None
            empty = ReportForm(plugin._ed2k_page_card()["content"][2]["html"])
            self.assertIn("disabled", empty.tags["select"][0])
            self.assertIn("disabled", empty.tags["button"][0])
            plugin._ed2k = ed2k.Ed2kLibrary(plugin._data_dir / "ed2k.db")
            plugin._ed2k.report_months = lambda: ["2026-12", "2026-11", "legacy"]
            library = plugin._ed2k
            library.save_report("2026-10")
            saved = plugin._data_dir / "ed2k" / library.report_name("2026-10")
            (saved.parent / "javorganizer-ed2k-2026-13.xlsx").write_bytes(b"not a valid month")
            card = plugin._ed2k_page_card()
            form = ReportForm(card["content"][2]["html"])
            self.assertEqual(form.tags["form"][0]["action"], "/api/v1/plugin/JavOrganizer/ed2k_page_download.xlsx")
            self.assertEqual(form.tags["select"][0]["name"], "report")
            expires = int(form.tags["input"][0]["value"])
            reports = {entry["value"].split(".")[0]: entry["value"] for entry in form.tags["option"]}
            self.assertEqual(list(reports), ["2026-11", "2026-10", "legacy"])
            response = plugin.api_ed2k_page_download(expires=expires, report=reports["2026-11"])
            self.assertIn("javorganizer-ed2k-2026-11.xlsx", response.headers["Content-Disposition"])
            self.assertTrue(response.content.startswith(b"PK"))
            with patch.object(library, "export_xlsx", side_effect=AssertionError("archive should be served directly")):
                response = plugin.api_ed2k_page_download(expires=expires, report=reports["2026-10"])
            self.assertEqual(response.content, saved.read_bytes())
            self.assertIn("javorganizer-ed2k-2026-10.xlsx", response.headers["Content-Disposition"])
            current = parse_qs(urlsplit(card["content"][1]["props"]["href"]).query)
            self.assertEqual(current["month"], ["2026-12"])
            self.assertEqual(plugin.api_ed2k_page_download("2026-12", expires, reports["2026-11"].split(".")[1]).status_code, 403)
            self.assertEqual(plugin.api_ed2k_page_download("2026-11", expires, "あ" * 64).status_code, 403)
            with patch.object(time, "time", return_value=expires + 1):
                self.assertEqual(plugin.api_ed2k_page_download(expires=expires, report=reports["2026-11"]).status_code, 403)

    def test_115_same_folder_rename_will_not_touch_existing_destination(self):
        tree = ast.parse((PLUGIN / "__init__.py").read_text(encoding="utf-8"))
        cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "JavOrganizer")
        method = next(node for node in cls.body if isinstance(node, ast.FunctionDef) and node.name == "_relocate_115")
        method.decorator_list = []
        scope = {"FileItem": object, "Path": Path, "PurePosixPath": PurePosixPath, "logger": Mock()}
        exec(compile(ast.Module(body=[method], type_ignores=[]), str(PLUGIN / "__init__.py"), "exec"), scope)
        source = types.SimpleNamespace(path="/video/ABC-123.mp4", fileid="12", size=500, type="file")
        existing = types.SimpleNamespace(fileid="13", size=500, type="file")
        operator = Mock()
        operator.get_item_strict.side_effect = [source, existing]
        move = scope["_relocate_115"]
        self.assertFalse(move(operator, source, "/video", "ABC-123-中字.mp4"))
        operator.rename.assert_not_called()
        operator.get_item_strict.side_effect = [source, None, source]
        self.assertTrue(move(operator, source, "/video", "ABC-123-中字.mp4"))
        operator.rename.assert_called_once_with(source, "ABC-123-中字.mp4")
        operator.move.assert_not_called()

    def test_ai_refusal_text_is_not_a_translation(self):
        self.assertTrue(translator.is_ai_refusal("抱歉，我无法翻译这段内容。"))
        self.assertTrue(translator.is_ai_refusal("I'm sorry, but I cannot translate this request."))
        self.assertFalse(translator.is_ai_refusal("A discussion of explicit sexual content in cinema."))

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

    def test_live_preview_uses_unsaved_naming_rules_and_sidecar_mode(self):
        tree = ast.parse((PLUGIN / "__init__.py").read_text(encoding="utf-8"))
        plugin = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "JavOrganizer")
        method = next(node for node in plugin.body if isinstance(node, ast.FunctionDef) and node.name == "api_naming_preview")
        from pathlib import PurePosixPath
        scope = {"__package__": "javorganizer", "PurePosixPath": PurePosixPath,
                 "build_target_paths": router.build_target_paths, "normalize_library_root": router.normalize_library_root,
                 "DEFAULT_TARGET_ROOT": router.DEFAULT_TARGET_ROOT, "media_title": naming.media_title,
                 "ParsedFile": models.ParsedFile, "JavMetadata": models.JavMetadata, "ActorInfo": models.ActorInfo}
        exec(compile(ast.Module(body=[method], type_ignores=[]), str(PLUGIN / "__init__.py"), "exec"), scope)
        preview = scope["api_naming_preview"]
        config = {"target_115_root": "/media/jav", "category_rules": "^ABC-123$ => 收藏",
                  "directory_template": '{{ category }}/{{ actor | default("待确认", true) }}/{{ number }}',
                  "video_template": "{{ number | lower }}", "video_suffix_template": "{{ resolution }}",
                  "multi_actor_threshold": "3", "multi_actor_label": "合演",
                  "artwork_name_mode": "plain"}
        result = preview(None, config)
        self.assertTrue(result["success"])
        single, group, unknown, *_ = result["examples"]
        self.assertEqual(single["path"], "/media/jav/收藏/演员甲/ABC-123/abc-123-4K.mp4")
        self.assertEqual(single["sidecars"], ["abc-123-4K.nfo", "poster.jpg", "fanart.jpg", "abc-123-4K.chs.srt"])
        self.assertIn("/合演/XYZ-456/xyz-456-CD1.mp4", group["path"])
        self.assertIn("/待确认/ABC-789/", unknown["path"])
        self.assertFalse(preview(None, {"video_template": "{{ number | missing_filter }}"})["success"])

    def test_path_does_not_escape_root(self):
        parsed = models.ParsedFile(raw_name="ABC-123.mp4", number="ABC-123")
        folder, _ = naming.build_named_paths(parsed, None, {"directory_template": "../../{{ number }}/C:\\evil"}, "/云下载")
        self.assertTrue(folder.startswith("/云下载/"))
        self.assertNotIn("..", folder)

    def test_requested_template_migration_and_media_library_root(self):
        pasted = naming.DEFAULT_DIRECTORY_TEMPLATE.replace(", true", "") + "\\"
        for number, category, actors, expected in [
            ("FC2-PPV-1234567", "fc2", ["演员"], "FC2/FC2-PPV-1234567"),
            ("300MIUM-123", "amateur", ["演员"], "素人/300MIUM-123"),
            ("ABC-123", "censored", ["演员"], "日本有码/演员/ABC-123"),
            ("ABC-123", "censored", [], "日本有码/未知演员/ABC-123"),
        ]:
            with self.subTest(category=category, actors=actors):
                parsed = models.ParsedFile(raw_name=number + ".mp4", number=number, category=category)
                meta = models.JavMetadata(number=number, title="标题", actors=[models.ActorInfo(name=a) for a in actors])
                folder, _, _ = router.build_target_paths(
                    parsed, default_root=r"E:\Media Library", meta=meta, naming={"directory_template": pasted}
                )
                self.assertEqual(folder, "E:/Media Library/" + expected)

    def test_old_routing_and_suffix_settings_cannot_override_the_naming_templates(self):
        config = {
            "routing_rules": "uncensored => /整理/R18已整理/岛国AV/无码",
            "preserve_suffix": True,
            "video_suffix_template": "{{ subtitle }}",
        }
        self.assertTrue(naming.migrate_naming_config(config))
        self.assertNotIn("routing_rules", config)
        self.assertNotIn("preserve_suffix", config)
        parsed = models.ParsedFile(
            raw_name="FC2-PPV-1234567-CD1.mp4", number="FC2-PPV-1234567",
            category="fc2", is_uncensored=True, has_chinese_sub=True, part_suffix="-CD1",
        )
        media_root = "/媒体库"
        folder, file, relative = router.build_target_paths(parsed, default_root=media_root, library_root=media_root, naming=config)
        self.assertEqual(folder, "/媒体库/FC2/FC2-PPV-1234567")
        self.assertEqual(relative, "FC2/FC2-PPV-1234567/FC2-PPV-1234567-中字-CD1.mp4")
        self.assertEqual(file, media_root + "/" + relative)

        config["preserve_suffix"] = False
        naming.migrate_naming_config(config)
        _, file, _ = router.build_target_paths(parsed, default_root=media_root, naming=config)
        self.assertTrue(file.endswith("/FC2-PPV-1234567-CD1.mp4"))
        self.assertEqual(config["video_suffix_template"], "")
        self.assertFalse(naming.migrate_naming_config(config))

        config["preserve_suffix"] = True
        naming.migrate_naming_config(config)
        self.assertEqual(config["video_suffix_template"], naming.DEFAULT_SUFFIX_TEMPLATE)

    def test_ed2k_bytes_and_exact_part_boundary(self):
        from Crypto.Hash import MD4

        with TemporaryDirectory() as temp:
            path = Path(temp) / "ABC-123.mp4"
            path.write_bytes(b"abc")
            digest, link = ed2k.ed2k_link(path, "ABC-123 中文.mp4", 3)
            self.assertEqual(digest, "A448017AAF21D8525FC10AE87AA6729D")
            self.assertEqual(link, "ed2k://|file|ABC-123%20%E4%B8%AD%E6%96%87.mp4|3|A448017AAF21D8525FC10AE87AA6729D|/")
            data = b"x" * ed2k.PART_SIZE
            path.write_bytes(data)
            expected = MD4.new(MD4.new(data).digest() + MD4.new().digest()).hexdigest().upper()
            self.assertEqual(ed2k.ed2k_link(path, path.name, len(data))[0], expected)

    @staticmethod
    def _ed2k_rows(workbook_bytes):
        with ZipFile(BytesIO(workbook_bytes)) as workbook:
            sheet = ElementTree.fromstring(workbook.read("xl/worksheets/sheet1.xml"))
        ns = {"x": ed2k.SHEET_NS}
        return [[cell.text for cell in row.findall("x:c/x:is/x:t", ns)] for row in sheet.findall(".//x:sheetData/x:row", ns)]

    def test_ed2k_only_collects_organized_completed_qb_videos(self):
        with TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            source = base / "incoming"
            source.mkdir()
            library = ed2k.Ed2kLibrary(base / "ed2k.db")
            file = source / "ABC-123.mp4"
            file.write_bytes(b"abc")
            other = source / "ABD-456.mp4"
            other.write_bytes(b"def")
            torrent = {"hash": "test-hash", "save_path": str(base), "content_path": str(source), "progress": 1}
            entry = {"name": file.name, "progress": 1, "size": 4}
            entries = [entry, {"name": other.name, "progress": 1, "size": 3},
                       {"name": "../ABD-456.mp4", "progress": 1, "size": 3}]
            qb = types.SimpleNamespace(get_files=lambda torrent_hash: entries, get_completed_torrents=lambda: [torrent])
            services = [("qb", qb)]
            self.assertEqual(library.collect_organized(services, (source,)), (0, []))
            library.enqueue("2026-11", "ABC-123", str(file))
            torrent["progress"] = .99
            self.assertEqual(library.collect_organized(services, (source,)), (0, []))
            torrent["progress"] = 1
            count, errors = library.collect_organized(services, (source,), force=True)
            self.assertEqual(count, 0)
            self.assertTrue(errors)
            self.assertFalse(library.can_clean("qb", qb, torrent, file, (source,)))

            entry["size"] = 3
            self.assertEqual(library.collect_organized(services, (source,), force=True), (1, []))
            self.assertFalse(library.can_clean("qb", qb, torrent, file, (source,)))
            self.assertEqual(library.collect_organized(services, (source,)), (0, []))
            library.enqueue("2026-12", "ABD-456")  # 115 event: match by number, within the configured qB path.
            self.assertEqual(library.collect_organized(services, (source,)), (1, []))
            self.assertTrue(library.can_clean("qb", qb, torrent, file, (source,)))

            for month, number in [("2026-11", "ABC-123"), ("2026-12", "ABD-456")]:
                workbook = base / "ed2k" / f"javorganizer-ed2k-{month}.xlsx"
                rows = self._ed2k_rows(workbook.read_bytes())
                self.assertEqual(rows[0], ["番号", "ED2K"])
                self.assertEqual(len(rows), 2)
                self.assertEqual(len(rows[1]), 2)
                self.assertEqual(rows[1][0], number)
                self.assertTrue(rows[1][1].startswith(f"ed2k://|file|{number}.mp4|3|"))
            with self.assertRaises(ValueError):
                library.export_xlsx("../2026-12")

    def test_ed2k_verified_move_survives_qb_missing_file_state_and_restart(self):
        with TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            folder = base / "downloads"
            folder.mkdir()
            source = folder / "ABC-789.mp4"
            source.write_bytes(b"moved")
            library = ed2k.Ed2kLibrary(base / "ed2k.db")
            torrent = {"hash": "move-hash", "save_path": str(folder), "content_path": str(source), "progress": 1}
            qb = types.SimpleNamespace(
                get_files=lambda tid: [{"name": source.name, "progress": 1, "size": 5}],
                get_completed_torrents=lambda: [torrent],
            )
            verified = library.verify_before_move([("qb", qb)], source, (folder,))
            self.assertIsNotNone(verified)
            self.assertEqual(len(self._ed2k_rows(library.export_xlsx("2026-12"))), 1)
            target = source.rename(base / "after-organize.mp4")
            library.enqueue("2026-12", "ABC-789", source=str(source), moved_to=str(target), verified=verified)
            restarted = ed2k.Ed2kLibrary(library.path)
            self.assertEqual(restarted.collect_organized([], (folder,)), (1, []))
            rows = self._ed2k_rows(restarted.export_xlsx("2026-12"))
            self.assertEqual(rows[1][0], "ABC-789")
            self.assertTrue(rows[1][1].startswith("ed2k://|file|ABC-789.mp4|5|"))

    def test_ed2k_preserves_legacy_links_without_assigning_an_invented_month(self):
        with TemporaryDirectory() as temp:
            library = ed2k.Ed2kLibrary(Path(temp) / "ed2k.db")
            link = "ed2k://|file|OLD-123.mp4|3|A448017AAF21D8525FC10AE87AA6729D|/"
            with library._connect() as conn:
                conn.execute("INSERT INTO links(number, size, digest, link) VALUES (?, ?, ?, ?)",
                             ("OLD-123", 3, "A448017AAF21D8525FC10AE87AA6729D", link))
            self.assertEqual(self._ed2k_rows(library.export_xlsx("legacy")), [["番号", "ED2K"], ["OLD-123", link]])
            self.assertEqual(self._ed2k_rows(library.export_xlsx("2026-12")), [["番号", "ED2K"]])

    def test_mteam_reserves_qb_reported_space_and_adds_r18_tag(self):
        source = (PLUGIN / "__init__.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "JavOrganizer")
        method = next(node for node in cls.body if isinstance(node, ast.FunctionDef) and node.name == "run_mteam_batch")
        gib = qbspace.GIB
        def service(free):
            return types.SimpleNamespace(
                qbc=types.SimpleNamespace(sync_maindata=lambda rid: {"server_state": {"free_space_on_disk": free}}),
                get_torrents=lambda: ([], False), add_torrent=Mock(return_value=(True, [])),
            )
        low, unreadable, good = service(9 * gib), service(None), service(13 * gib)
        rows = [
            {"id": "1", "name": "START-663", "size": 2 * gib, "status": {"seeders": 5}},
            {"id": "2", "name": "START-664", "size": 2 * gib, "status": {"seeders": 5}},
        ]
        client = types.SimpleNamespace(search_adult=Mock(return_value=(rows, 1)), fetch_torrent_bytes=Mock(return_value=b"torrent"))
        scope = {
            "Any": Any, "Dict": Dict, "Optional": Optional, "List": List, "GIB": gib,
            "reported_free_bytes": qbspace.reported_free_bytes, "MTeamClient": client,
            "time": types.SimpleNamespace(sleep=lambda _: None), "logger": Mock(),
            "settings": types.SimpleNamespace(TORRENT_TAG="MOVIEPILOT"), "parse_file": parser.parse_file,
            "detect_mteam_features": mteam.detect_mteam_features,
        }
        exec(compile(ast.Module(body=[method], type_ignores=[]), str(PLUGIN / "__init__.py"), "exec"), scope)
        store = Mock()
        store.get_state.return_value = "1"
        store.is_already_pushed.return_value = False
        plugin = types.SimpleNamespace(
            _enabled=True, _mteam_lock=Lock(), _mteam_store=store,
            _get_mteam_site_config=lambda: ("test", "example.test", False),
            _get_qb_services=lambda: [("low", low), ("unreadable", unreadable), ("good", good)],
            _config={"mteam_min_free_gb": 10, "mteam_only_free": False, "mteam_max_pages": 1},
            _watch_local_dirs=lambda: ["/downloads"], _done_numbers_from_history=lambda: set(),
        )
        result = scope["run_mteam_batch"](plugin)
        self.assertEqual(result["qb_free_gb"], {"low": 9, "unreadable": None, "good": 13})
        self.assertEqual(result["pushed"], 1)
        self.assertEqual(result["skipped"]["disk_space"], 1)
        low.add_torrent.assert_not_called()
        unreadable.add_torrent.assert_not_called()
        good.add_torrent.assert_called_once()
        self.assertEqual(good.add_torrent.call_args.kwargs["tag"], ["MOVIEPILOT", "JavOrganizer", "R18"])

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
        with patch.object(engine, "get_cached", return_value=None), patch.object(engine, "_call_source", side_effect=scrape), patch.object(engine, "_aggregate", side_effect=lambda number, category, results, **kwargs: models.JavMetadata(number=number, title=",".join(results))), patch.object(engine, "save_cache"):
            result = engine.scrape(parsed)
        self.assertEqual(calls, ["fc2", "javdb", "javbus", "fc2_official", "theporndb"])
        self.assertEqual(result.title, "fc2_official,theporndb")

        calls.clear()
        with patch.object(engine, "get_cached", return_value=None), patch.object(engine, "_call_source", side_effect=lambda source, number: calls.append(source) or models.JavMetadata(number=number, title=source)), patch.object(engine, "_aggregate", side_effect=lambda number, category, results, **kwargs: models.JavMetadata(number=number, title=",".join(results))), patch.object(engine, "save_cache"):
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
