"""Chinese translator defaulting to Google Gemini API with Google Translate fallback."""
from __future__ import annotations

import json
import os
import re
import urllib.parse
from typing import Dict, List, Optional

import requests

from .models import JavMetadata

DEFAULT_GEMINI_MODEL = "gemini-4-hydrogen"
DEFAULT_COMPAT_MODEL = "deepseek-chat"
DEFAULT_COMPAT_URL = "https://api.deepseek.com"
DEPRECATED_GEMINI_PREFIXES = ("gemini-2.5", "gemini-2.0", "gemini-1.5", "gemini-1.0")

TRAD_TO_SIMP = str.maketrans({'愛': '爱', '罷': '罢', '備': '备', '邊': '边', '變': '变', '標': '标', '表': '表', '別': '别', '併': '并', '補': '补', '參': '参', '殘': '残', '層': '层', '產': '产', '長': '长', '場': '场', '車': '车', '徹': '彻', '塵': '尘', '稱': '称', '懲': '惩', '持': '持', '遲': '迟', '齒': '齿', '蟲': '虫', '衝': '冲', '處': '处', '觸': '触', '傳': '传', '創': '创', '純': '纯', '詞': '词', '從': '从', '叢': '丛', '錯': '错', '達': '达', '帶': '带', '單': '单', '擔': '担', '當': '当', '黨': '党', '導': '导', '道': '道', '得': '得', '燈': '灯', '鄧': '邓', '敵': '敌', '點': '点', '電': '电', '調': '调', '頂': '顶', '訂': '订', '動': '动', '獨': '独', '讀': '读', '斷': '断', '對': '对', '隊': '队', '惡': '恶', '發': '发', '髮': '发', '罰': '罚', '繁': '繁', '範': '范', '飯': '饭', '訪': '访', '飛': '飞', '費': '费', '紛': '纷', '奮': '奋', '風': '风', '豐': '丰', '鋒': '锋', '逢': '逢', '復': '复', '複': '复', '婦': '妇', '該': '该', '蓋': '盖', '概': '概', '乾': '干', '趕': '赶', '幹': '干', '鋼': '钢', '剛': '刚', '綱': '纲', '個': '个', '給': '给', '構': '构', '購': '购', '夠': '够', '顧': '顾', '掛': '挂', '關': '关', '觀': '观', '館': '馆', '慣': '惯', '廣': '广', '規': '规', '歸': '归', '軌': '轨', '國': '国', '過': '过', '還': '还', '漢': '汉', '號': '号', '核': '核', '賀': '贺', '紅': '红', '後': '后', '護': '护', '華': '华', '畫': '画', '話': '话', '懷': '怀', '壞': '坏', '歡': '欢', '環': '环', '換': '换', '黃': '黄', '會': '会', '毀': '毁', '匯': '汇', '繪': '绘', '獲': '获', '貨': '货', '機': '机', '積': '积', '擊': '击', '激': '激', '級': '级', '極': '极', '幾': '几', '紀': '纪', '記': '记', '繼': '继', '價': '价', '駕': '驾', '堅': '坚', '監': '监', '減': '减', '檢': '检', '簡': '简', '見': '见', '劍': '剑', '將': '将', '講': '讲', '獎': '奖', '較': '较', '階': '阶', '節': '节', '潔': '洁', '結': '结', '解': '解', '進': '进', '盡': '尽', '緊': '紧', '經': '经', '驚': '惊', '競': '竞', '鏡': '镜', '淨': '净', '舊': '旧', '舉': '举', '劇': '剧', '據': '据', '距': '距', '開': '开', '課': '课', '庫': '库', '誇': '夸', '塊': '块', '寬': '宽', '況': '况', '礦': '矿', '虧': '亏', '擴': '扩', '來': '来', '賴': '赖', '藍': '蓝', '覽': '览', '欄': '栏', '蘭': '兰', '爛': '烂', '勞': '劳', '樂': '乐', '類': '类', '離': '离', '禮': '礼', '裏': '里', '裡': '里', '歷': '历', '麗': '丽', '聯': '联', '憐': '怜', '練': '练', '煉': '炼', '涼': '凉', '兩': '两', '亮': '亮', '療': '疗', '烈': '烈', '鄰': '邻', '領': '领', '劉': '刘', '龍': '龙', '樓': '楼', '盧': '卢', '蘆': '芦', '魯': '鲁', '陸': '陆', '錄': '录', '慮': '虑', '綠': '绿', '論': '论', '羅': '罗', '媽': '妈', '馬': '马', '碼': '码', '買': '买', '賣': '卖', '麥': '麦', '滿': '满', '毛': '毛', '麼': '么', '沒': '没', '門': '门', '們': '们', '夢': '梦', '謎': '谜', '密': '密', '秘': '秘', '麵': '面', '滅': '灭', '敏': '敏', '摸': '摸', '魔': '魔', '默': '默', '哪': '哪', '內': '内', '難': '难', '腦': '脑', '鬧': '闹', '熱': '热', '認': '认', '榮': '荣', '軟': '软', '銳': '锐', '賽': '赛', '掃': '扫', '殺': '杀', '紗': '纱', '傷': '伤', '商': '商', '賞': '赏', '設': '设', '涉': '涉', '審': '审', '聲': '声', '勝': '胜', '師': '师', '時': '时', '實': '实', '識': '识', '適': '适', '釋': '释', '獸': '兽', '書': '书', '輸': '输', '屬': '属', '術': '术', '樹': '树', '數': '数', '雙': '双', '誰': '谁', '稅': '税', '順': '顺', '說': '说', '碩': '硕', '絲': '丝', '鬆': '松', '蘇': '苏', '訴': '诉', '肅': '肃', '雖': '虽', '隨': '随', '歲': '岁', '孫': '孙', '損': '损', '縮': '缩', '鎖': '锁', '檯': '台', '態': '态', '湯': '汤', '糖': '糖', '討': '讨', '騰': '腾', '體': '体', '條': '条', '貼': '贴', '鐵': '铁', '廳': '厅', '聽': '听', '統': '统', '頭': '头', '圖': '图', '塗': '涂', '團': '团', '脫': '脱', '萬': '万', '網': '网', '衛': '卫', '為': '为', '違': '违', '維': '维', '偉': '伟', '偽': '伪', '溫': '温', '聞': '闻', '烏': '乌', '無': '无', '吳': '吴', '務': '务', '誤': '误', '犧': '牺', '習': '习', '襲': '袭', '戲': '戏', '係': '系', '狹': '狭', '鮮': '鲜', '纖': '纤', '顯': '显', '險': '险', '現': '现', '獻': '献', '縣': '县', '線': '线', '鄉': '乡', '響': '响', '項': '项', '銷': '销', '曉': '晓', '協': '协', '寫': '写', '謝': '谢', '興': '兴', '選': '选', '學': '学', '尋': '寻', '訊': '讯', '壓': '压', '亞': '亚', '煙': '烟', '嚴': '严', '顏': '颜', '演': '演', '驗': '验', '厭': '厌', '揚': '扬', '陽': '阳', '楊': '杨', '養': '养', '樣': '样', '腰': '腰', '搖': '摇', '遙': '遥', '藥': '药', '爺': '爷', '業': '业', '葉': '叶', '頁': '页', '醫': '医', '儀': '仪', '遺': '遗', '義': '义', '議': '议', '藝': '艺', '異': '异', '億': '亿', '陰': '阴', '銀': '银', '飲': '饮', '應': '应', '嬰': '婴', '鷹': '鹰', '迎': '迎', '營': '营', '影': '影', '硬': '硬', '擁': '拥', '優': '优', '憂': '忧', '郵': '邮', '猶': '犹', '遊': '游', '魚': '鱼', '漁': '渔', '娛': '娱', '與': '与', '語': '语', '獄': '狱', '預': '预', '元': '元', '園': '园', '員': '员', '圓': '圆', '援': '援', '遠': '远', '願': '愿', '約': '约', '躍': '跃', '雲': '云', '運': '运', '雜': '杂', '災': '灾', '載': '载', '暫': '暂', '贊': '赞', '髒': '脏', '責': '责', '擇': '择', '澤': '泽', '增': '增', '贈': '赠', '紮': '扎', '戰': '战', '張': '张', '漲': '涨', '賬': '账', '這': '这', '真': '真', '針': '针', '診': '诊', '鎮': '镇', '陣': '阵', '爭': '争', '徵': '征', '整': '整', '證': '证', '鄭': '郑', '織': '织', '職': '职', '執': '执', '紙': '纸', '製': '制', '質': '质', '終': '终', '鐘': '钟', '種': '种', '眾': '众', '週': '周', '晝': '昼', '豬': '猪', '著': '着', '註': '注', '駐': '驻', '專': '专', '磚': '砖', '轉': '转', '賺': '赚', '裝': '装', '狀': '状', '準': '准', '資': '资', '總': '总', '縱': '纵', '組': '组', '嘴': '嘴', '罪': '罪', '尊': '尊'})


def to_simplified(text: str) -> str:
    if not text:
        return ""
    return text.translate(TRAD_TO_SIMP)


def _normalize_gemini_model(model: str) -> str:
    m = (model or "").strip()
    if not m:
        return DEFAULT_GEMINI_MODEL
    low = m.lower()
    if any(low.startswith(p) for p in DEPRECATED_GEMINI_PREFIXES) or not low.startswith("gemini-"):
        return DEFAULT_GEMINI_MODEL
    return m


class ModelListError(ValueError):
    """A sanitized model-discovery failure, suitable for the plugin UI."""


def provider_settings(config: dict, provider: str) -> dict[str, str]:
    legacy = str(config.get("ai_provider") or "gemini") == provider

    def current(key: str, default: str = "") -> str:
        value = config.get(f"{key}_{provider}", config.get(key, default) if legacy else default)
        return value.strip() if isinstance(value, str) else default

    base = current("ai_base_url")
    model = current("ai_model")
    if provider == "gemini":
        # Explicitly chosen models from the provider list must not be rewritten.
        if not model:
            model = DEFAULT_GEMINI_MODEL
    elif provider == "openai":
        if f"ai_model_{provider}" not in config and model == DEFAULT_GEMINI_MODEL and not base:
            model = ""
        if not model and not base:
            model = DEFAULT_COMPAT_MODEL
    return {"model": model, "base_url": base, "api_key": current("ai_api_key")}


def _api_base(base: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(base.strip())
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.query or parsed.fragment
                or any(ord(char) <= 32 or char == "\\" for char in base)):
            raise ValueError
        _ = parsed.port
    except ValueError:
        raise ModelListError("Base URL 必须是有效的 HTTP(S) API 地址，不含用户名、密码、查询参数或片段") from None
    return base.rstrip("/")


def _gemini_api_parts(base: str) -> tuple[str, str]:
    base = _api_base(base or "https://generativelanguage.googleapis.com")
    if base.rsplit("/", 1)[-1] in ("v1", "v1beta", "v1alpha"):
        return tuple(base.rsplit("/", 1))
    return base, "v1beta"


def list_provider_models(provider: str, base_url: str, api_key: str, proxy: str = "") -> list[str]:
    """Discover only against the selected provider's configured endpoint."""
    if provider not in ("gemini", "openai"):
        raise ModelListError("当前引擎没有可读取的模型列表")
    if not api_key:
        raise ModelListError("请先填写并保存当前引擎的 API Key")
    if provider == "gemini":
        root, version = _gemini_api_parts(base_url)
        url = f"{root}/{version}/models"
        headers = {"x-goog-api-key": api_key}
    else:
        url = f"{_api_base(base_url or DEFAULT_COMPAT_URL)}/models"
        headers = {"Authorization": f"Bearer {api_key}"}
    models: set[str] = set()
    page_token = None
    seen_tokens: set[str] = set()
    try:
        with requests.Session() as session:
            session.trust_env = False
            for _ in range(4):
                params = {"pageSize": 1000} if provider == "gemini" else None
                if page_token:
                    params["pageToken"] = page_token
                with session.get(
                    url, headers=headers, params=params,
                    proxies={"http": proxy, "https": proxy} if proxy else None,
                    timeout=(4, 8), allow_redirects=False, stream=True,
                ) as response:
                    status = response.status_code
                    if status != 200:
                        if status in (401, 403):
                            raise ModelListError("模型列表未授权：请检查 API Key 和权限")
                        if status in (404, 405, 501):
                            raise ModelListError("当前服务未提供模型列表，或 Base URL 不正确；仍可手动填写模型 ID")
                        if status == 429:
                            raise ModelListError("模型接口请求过多，请稍后再试")
                        raise ModelListError(f"模型接口返回 HTTP {status}")
                    content = bytearray()
                    for chunk in response.iter_content(chunk_size=65536):
                        content.extend(chunk)
                        if len(content) > 2 * 1024 * 1024:
                            raise ModelListError("模型列表响应过大，已停止读取")
                payload = json.loads(content)
                field = "models" if provider == "gemini" else "data"
                if not isinstance(payload, dict) or not isinstance(payload.get(field), list):
                    raise ModelListError("模型列表格式不兼容，可手动填写模型 ID")
                for entry in payload[field]:
                    if not isinstance(entry, dict):
                        continue
                    if provider == "gemini":
                        methods = entry.get("supportedGenerationMethods")
                        if not isinstance(methods, list) or "generateContent" not in methods:
                            continue
                        name = entry.get("name")
                        name = name.removeprefix("models/") if isinstance(name, str) else ""
                    else:
                        name = entry.get("id")
                    if isinstance(name, str) and 0 < len(name) <= 200 and not any(ord(c) < 32 for c in name):
                        models.add(name)
                page_token = payload.get("nextPageToken") if provider == "gemini" else None
                if not page_token:
                    break
                if not isinstance(page_token, str) or len(page_token) > 4096 or page_token in seen_tokens:
                    raise ModelListError("模型列表分页异常，可手动填写模型 ID")
                seen_tokens.add(page_token)
            else:
                raise ModelListError("模型列表页数过多，可手动填写模型 ID")
    except ModelListError:
        raise
    except (requests.RequestException, ValueError, UnicodeError):
        raise ModelListError("无法读取 API 模型列表，请检查 Base URL、网络和代理") from None
    if not models:
        raise ModelListError("服务未返回可用模型，可手动填写模型 ID")
    return sorted(models, key=str.casefold)


class Translator:
    """Translates titles, plots, and subtitles to Simplified Chinese."""

    def __init__(
        self,
        provider: str = "gemini",
        api_key: str = "",
        model: str = DEFAULT_GEMINI_MODEL,
        base_url: str = "",
        proxy: Optional[str] = None,
        use_mp_proxy: bool = True,
        plot_translate_mode: str = "follow_ai",
        exact_model: bool = False,
    ):
        self.provider = (provider or "gemini").lower().strip()
        self.api_key = (api_key or "").strip()
        self.model = (model or "").strip() if exact_model else (
            _normalize_gemini_model(model) if self.provider == "gemini" else (model or DEFAULT_COMPAT_MODEL).strip()
        )
        self.base_url = (base_url or "").strip()
        self.proxy = self._resolve_proxy(proxy, use_mp_proxy)
        mode = (plot_translate_mode or "follow_ai").lower().strip()
        self.plot_translate_mode = mode if mode in ("follow_ai", "google", "off") else "follow_ai"

    @staticmethod
    def _resolve_proxy(proxy: Optional[str], use_mp_proxy: bool) -> str:
        p = (proxy or "").strip()
        if not p and use_mp_proxy:
            try:
                from app.core.config import settings  # type: ignore

                mp_proxy = getattr(settings, "PROXY_HOST", None) or getattr(settings, "PROXY", None)
                if isinstance(mp_proxy, dict):
                    p = mp_proxy.get("https") or mp_proxy.get("http") or ""
                elif isinstance(mp_proxy, str):
                    p = mp_proxy.strip()
            except Exception:
                pass
            if not p:
                p = os.environ.get("https_proxy") or os.environ.get("http_proxy") or ""
        if p and not p.startswith("http"):
            p = f"http://{p}"
        return p

    def _translate_google(self, text: str) -> str:
        if not text:
            return ""
        url = (
            "https://translate.googleapis.com/translate_a/single"
            f"?client=gtx&sl=auto&tl=zh-CN&dt=t&q={urllib.parse.quote(text)}"
        )
        proxies = {"http": self.proxy, "https": self.proxy} if self.proxy else None
        try:
            r = requests.get(url, proxies=proxies, timeout=15)
            if r.status_code != 200:
                return ""
            data = r.json()
            if isinstance(data, list) and data and isinstance(data[0], list):
                return "".join(seg[0] for seg in data[0] if isinstance(seg, list) and seg and seg[0]).strip()
        except Exception:
            return ""
        return ""

    def _translate_gemini(self, prompt: str) -> str:
        if not self.api_key or not self.model:
            return ""
        try:
            import httpx
            from google import genai  # type: ignore

            http_opts: Dict[str, object] = {"api_version": "v1beta"}
            if self.base_url:
                http_opts["base_url"], http_opts["api_version"] = _gemini_api_parts(self.base_url)
            if self.proxy:
                http_opts["httpx_client"] = httpx.Client(proxy=self.proxy, timeout=30)
            client = genai.Client(api_key=self.api_key, http_options=http_opts or None)
            resp = client.models.generate_content(
                model=self.model,
                contents=prompt,
            )
            txt = (getattr(resp, "text", None) or "").strip()
            return txt
        except Exception:
            return ""

    def _translate_openai(self, prompt: str) -> str:
        if not self.api_key or not self.model:
            return ""
        try:
            import httpx
            from openai import OpenAI  # type: ignore

            http_client = httpx.Client(proxy=self.proxy, timeout=30) if self.proxy else None
            client = OpenAI(
                api_key=self.api_key,
                base_url=_api_base(self.base_url or DEFAULT_COMPAT_URL),
                http_client=http_client,
            )
            resp = client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": "你是一个专业的日本影视元数据与字幕翻译助手，只输出翻译后的简体中文结果，不要添加任何多余解释。"},
                    {"role": "user", "content": prompt},
                ],
                temperature=0.3,
            )
            return (resp.choices[0].message.content or "").strip()
        except Exception:
            return ""

    def translate_text(self, text: str, kind: str = "title") -> str:
        if not text or not text.strip():
            return ""
        if self.provider == "off":
            return to_simplified(text)

        if self.provider in ("gemini", "openai") and self.api_key:
            if kind == "title":
                prompt = f"将以下日本成人影片标题精准翻译为自然流畅的简体中文，只输出译文：\n{text}"
            else:
                prompt = f"将以下日本成人影片剧情简介精准翻译为自然流畅的简体中文，只输出译文：\n{text}"
            out = self._translate_gemini(prompt) if self.provider == "gemini" else self._translate_openai(prompt)
            if out:
                return to_simplified(out)

        # Fallback: free Google Translate
        g_out = self._translate_google(text)
        return to_simplified(g_out or text)

    def translate_plot(self, plot: str) -> str:
        if not plot or not plot.strip():
            return ""
        if self.plot_translate_mode == "off":
            return ""
        if self.plot_translate_mode == "google":
            return to_simplified(self._translate_google(plot) or plot)
        return self.translate_text(plot, kind="plot")

    def translate_metadata(self, meta: JavMetadata) -> JavMetadata:
        if self.provider == "off":
            if meta.title_zh:
                meta.title_zh = to_simplified(meta.title_zh)
            if self.plot_translate_mode == "off":
                meta.plot_zh = ""
            elif meta.plot and not meta.plot_zh and self.plot_translate_mode == "google":
                meta.plot_zh = self.translate_plot(meta.plot)
            return meta

        # If JavDB already gave Chinese title without Japanese kana, simplify it; otherwise translate
        has_kana = bool(re.search(r"[\u3040-\u30ff]", meta.title_zh or ""))
        if meta.title_zh and not has_kana:
            meta.title_zh = to_simplified(meta.title_zh)
        elif meta.title or meta.title_zh:
            meta.title_zh = self.translate_text(meta.title_zh or meta.title, kind="title")

        if self.plot_translate_mode == "off":
            meta.plot_zh = ""
        elif meta.plot and not meta.plot_zh:
            meta.plot_zh = self.translate_plot(meta.plot)

        return meta

    def translate_srt_blocks(self, srt_text: str, batch_size: int = 25) -> str:
        """Translate SRT subtitle blocks to Simplified Chinese preserving indices & timestamps."""
        blocks = re.split(r"\r?\n\r?\n", srt_text.strip())
        parsed_blocks = []
        for b in blocks:
            lines = [l.rstrip("\r") for l in b.splitlines()]
            if len(lines) >= 3 and "-->" in lines[1]:
                parsed_blocks.append((lines[0], lines[1], "\n".join(lines[2:])))
            elif len(lines) >= 2 and "-->" in lines[0]:
                parsed_blocks.append((str(len(parsed_blocks) + 1), lines[0], "\n".join(lines[1:])))
        if not parsed_blocks:
            return srt_text

        translated_lines: List[str] = []
        for i in range(0, len(parsed_blocks), batch_size):
            chunk = parsed_blocks[i : i + batch_size]
            payload = {str(idx): txt for idx, (_, _, txt) in enumerate(chunk)}
            prompt = (
                "将以下 JSON 字典中每条外语字幕翻译为自然口语化的简体中文，"
                "严格返回相同键名的 JSON 对象，不要包含 Markdown 代码块或任何多余文字：\n"
                + json.dumps(payload, ensure_ascii=False)
            )
            res_map: Optional[Dict[str, str]] = None
            raw = ""
            if self.provider == "gemini" and self.api_key:
                raw = self._translate_gemini(prompt)
            elif self.provider == "openai" and self.api_key:
                raw = self._translate_openai(prompt)
            if raw:
                cleaned = re.sub(r"^```json\s*|\s*```$", "", raw.strip(), flags=re.IGNORECASE)
                try:
                    obj = json.loads(cleaned)
                    if isinstance(obj, dict):
                        res_map = {str(k): str(v) for k, v in obj.items()}
                except Exception:
                    res_map = None

            for idx, (seq, ts, orig_txt) in enumerate(chunk):
                if res_map and str(idx) in res_map:
                    zh_txt = to_simplified(res_map[str(idx)])
                else:
                    zh_txt = self._translate_google(orig_txt) or orig_txt
                    zh_txt = to_simplified(zh_txt)
                translated_lines.append(f"{seq}\n{ts}\n{zh_txt}")

        return "\n\n".join(translated_lines) + "\n"
