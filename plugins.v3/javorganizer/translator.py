"""Chinese translator defaulting to Google Gemini API with Google Translate fallback."""
from __future__ import annotations

import json
import os
import re
import urllib.parse
from typing import Dict, List, Optional, Tuple

import requests

from .models import JavMetadata

DEFAULT_GEMINI_MODEL = "gemini-4-hydrogen"
DEPRECATED_GEMINI_PREFIXES = ("gemini-2.5", "gemini-2.0", "gemini-1.5", "gemini-1.0")

_AI_REFUSAL_RE = re.compile(
    r"(?:抱歉.{0,12}(?:无法|不能).{0,12}(?:翻译|完成|处理|生成)|我(?:无法|不能)(?:完成此)?翻译"
    r"|根据(?:内容)?安全(?:准则|政策)|I(?:'m| am)\s+sorry,?\s+(?:but\s+)?I\s+cannot"
    r"|I\s+cannot\s+(?:translate|fulfill this request)|As\s+an\s+AI\b.{0,32}\bcannot\b)",
    re.IGNORECASE,
)


def is_ai_refusal(text: str) -> bool:
    return bool(_AI_REFUSAL_RE.search(text or ""))

TRAD_TO_SIMP = str.maketrans({'愛': '爱', '罷': '罢', '備': '备', '邊': '边', '變': '变', '標': '标', '表': '表', '別': '别', '併': '并', '補': '补', '參': '参', '殘': '残', '層': '层', '產': '产', '長': '长', '場': '场', '車': '车', '徹': '彻', '塵': '尘', '稱': '称', '懲': '惩', '持': '持', '遲': '迟', '齒': '齿', '蟲': '虫', '衝': '冲', '處': '处', '觸': '触', '傳': '传', '創': '创', '純': '纯', '詞': '词', '從': '从', '叢': '丛', '錯': '错', '達': '达', '帶': '带', '單': '单', '擔': '担', '當': '当', '黨': '党', '導': '导', '道': '道', '得': '得', '燈': '灯', '鄧': '邓', '敵': '敌', '點': '点', '電': '电', '調': '调', '頂': '顶', '訂': '订', '動': '动', '獨': '独', '讀': '读', '斷': '断', '對': '对', '隊': '队', '惡': '恶', '發': '发', '髮': '发', '罰': '罚', '繁': '繁', '範': '范', '飯': '饭', '訪': '访', '飛': '飞', '費': '费', '紛': '纷', '奮': '奋', '風': '风', '豐': '丰', '鋒': '锋', '逢': '逢', '復': '复', '複': '复', '婦': '妇', '該': '该', '蓋': '盖', '概': '概', '乾': '干', '趕': '赶', '幹': '干', '鋼': '钢', '剛': '刚', '綱': '纲', '個': '个', '給': '给', '構': '构', '購': '购', '夠': '够', '顧': '顾', '掛': '挂', '關': '关', '觀': '观', '館': '馆', '慣': '惯', '廣': '广', '規': '规', '歸': '归', '軌': '轨', '國': '国', '過': '过', '還': '还', '漢': '汉', '號': '号', '核': '核', '賀': '贺', '紅': '红', '後': '后', '護': '护', '華': '华', '畫': '画', '話': '话', '懷': '怀', '壞': '坏', '歡': '欢', '環': '环', '換': '换', '黃': '黄', '會': '会', '毀': '毁', '匯': '汇', '繪': '绘', '獲': '获', '貨': '货', '機': '机', '積': '积', '擊': '击', '激': '激', '級': '级', '極': '极', '幾': '几', '紀': '纪', '記': '记', '繼': '继', '價': '价', '駕': '驾', '堅': '坚', '監': '监', '減': '减', '檢': '检', '簡': '简', '見': '见', '劍': '剑', '將': '将', '講': '讲', '獎': '奖', '較': '较', '階': '阶', '節': '节', '潔': '洁', '結': '结', '解': '解', '進': '进', '盡': '尽', '緊': '紧', '經': '经', '驚': '惊', '競': '竞', '鏡': '镜', '淨': '净', '舊': '旧', '舉': '举', '劇': '剧', '據': '据', '距': '距', '開': '开', '課': '课', '庫': '库', '誇': '夸', '塊': '块', '寬': '宽', '況': '况', '礦': '矿', '虧': '亏', '擴': '扩', '來': '来', '賴': '赖', '藍': '蓝', '覽': '览', '欄': '栏', '蘭': '兰', '爛': '烂', '勞': '劳', '樂': '乐', '類': '类', '離': '离', '禮': '礼', '裏': '里', '裡': '里', '歷': '历', '麗': '丽', '聯': '联', '憐': '怜', '練': '练', '煉': '炼', '涼': '凉', '兩': '两', '亮': '亮', '療': '疗', '烈': '烈', '鄰': '邻', '領': '领', '劉': '刘', '龍': '龙', '樓': '楼', '盧': '卢', '蘆': '芦', '魯': '鲁', '陸': '陆', '錄': '录', '慮': '虑', '綠': '绿', '論': '论', '羅': '罗', '媽': '妈', '馬': '马', '碼': '码', '買': '买', '賣': '卖', '麥': '麦', '滿': '满', '毛': '毛', '麼': '么', '沒': '没', '門': '门', '們': '们', '夢': '梦', '謎': '谜', '密': '密', '秘': '秘', '麵': '面', '滅': '灭', '敏': '敏', '摸': '摸', '魔': '魔', '默': '默', '哪': '哪', '內': '内', '難': '难', '腦': '脑', '鬧': '闹', '熱': '热', '認': '认', '榮': '荣', '軟': '软', '銳': '锐', '賽': '赛', '掃': '扫', '殺': '杀', '紗': '纱', '傷': '伤', '商': '商', '賞': '赏', '設': '设', '涉': '涉', '審': '审', '聲': '声', '勝': '胜', '師': '师', '時': '时', '實': '实', '識': '识', '適': '适', '釋': '释', '獸': '兽', '書': '书', '輸': '输', '屬': '属', '術': '术', '樹': '树', '數': '数', '雙': '双', '誰': '谁', '稅': '税', '順': '顺', '說': '说', '碩': '硕', '絲': '丝', '鬆': '松', '蘇': '苏', '訴': '诉', '肅': '肃', '雖': '虽', '隨': '随', '歲': '岁', '孫': '孙', '損': '损', '縮': '缩', '鎖': '锁', '檯': '台', '態': '态', '湯': '汤', '糖': '糖', '討': '讨', '騰': '腾', '體': '体', '條': '条', '貼': '贴', '鐵': '铁', '廳': '厅', '聽': '听', '統': '统', '頭': '头', '圖': '图', '塗': '涂', '團': '团', '脫': '脱', '萬': '万', '網': '网', '衛': '卫', '為': '为', '違': '违', '維': '维', '偉': '伟', '偽': '伪', '溫': '温', '聞': '闻', '烏': '乌', '無': '无', '吳': '吴', '務': '务', '誤': '误', '犧': '牺', '習': '习', '襲': '袭', '戲': '戏', '係': '系', '狹': '狭', '鮮': '鲜', '纖': '纤', '顯': '显', '險': '险', '現': '现', '獻': '献', '縣': '县', '線': '线', '鄉': '乡', '響': '响', '項': '项', '銷': '销', '曉': '晓', '協': '协', '寫': '写', '謝': '谢', '興': '兴', '選': '选', '學': '学', '尋': '寻', '訊': '讯', '壓': '压', '亞': '亚', '煙': '烟', '嚴': '严', '顏': '颜', '演': '演', '驗': '验', '厭': '厌', '揚': '扬', '陽': '阳', '楊': '杨', '養': '养', '樣': '样', '腰': '腰', '搖': '摇', '遙': '遥', '藥': '药', '爺': '爷', '業': '业', '葉': '叶', '頁': '页', '醫': '医', '儀': '仪', '遺': '遗', '義': '义', '議': '议', '藝': '艺', '異': '异', '億': '亿', '陰': '阴', '銀': '银', '飲': '饮', '應': '应', '嬰': '婴', '鷹': '鹰', '迎': '迎', '營': '营', '影': '影', '硬': '硬', '擁': '拥', '優': '优', '憂': '忧', '郵': '邮', '猶': '犹', '遊': '游', '魚': '鱼', '漁': '渔', '娛': '娱', '與': '与', '語': '语', '獄': '狱', '預': '预', '元': '元', '園': '园', '員': '员', '圓': '圆', '援': '援', '遠': '远', '願': '愿', '約': '约', '躍': '跃', '雲': '云', '運': '运', '雜': '杂', '災': '灾', '載': '载', '暫': '暂', '贊': '赞', '髒': '脏', '責': '责', '擇': '择', '澤': '泽', '增': '增', '贈': '赠', '紮': '扎', '戰': '战', '張': '张', '漲': '涨', '賬': '账', '這': '这', '真': '真', '針': '针', '診': '诊', '鎮': '镇', '陣': '阵', '爭': '争', '徵': '征', '整': '整', '證': '证', '鄭': '郑', '織': '织', '職': '职', '執': '执', '紙': '纸', '製': '制', '質': '质', '終': '终', '鐘': '钟', '種': '种', '眾': '众', '週': '周', '晝': '昼', '豬': '猪', '著': '着', '註': '注', '駐': '驻', '專': '专', '磚': '砖', '轉': '转', '賺': '赚', '裝': '装', '狀': '状', '準': '准', '資': '资', '總': '总', '縱': '纵', '組': '组', '嘴': '嘴', '罪': '罪', '尊': '尊'})


def to_simplified(text: str) -> str:
    if not text:
        return ""
    return text.translate(TRAD_TO_SIMP)


def _normalize_gemini_model(model: str) -> str:
    return (model or "").strip() or DEFAULT_GEMINI_MODEL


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
    ):
        self.provider = (provider or "gemini").lower().strip()
        self.api_key = (api_key or "").strip()
        self.model = _normalize_gemini_model(model) if self.provider == "gemini" else (model or "deepseek-chat").strip()
        self.base_url = (base_url or "").strip()
        self.proxy = self._resolve_proxy(proxy, use_mp_proxy)
        mode = (plot_translate_mode or "follow_ai").lower().strip()
        self.plot_translate_mode = mode if mode in ("follow_ai", "google", "off") else "follow_ai"
        self.last_ai_error: str = ""

    def list_models(self) -> List[str]:
        """Read models from the configured provider using the saved API key."""
        if self.provider not in ("gemini", "openai"):
            raise ValueError("当前翻译引擎没有模型列表")
        if not self.api_key:
            raise ValueError("请先保存 AI API Key")
        proxies = {"http": self.proxy, "https": self.proxy} if self.proxy else None
        if self.provider == "gemini":
            base = self.base_url.rstrip("/") if self.base_url else "https://generativelanguage.googleapis.com/v1beta"
            headers = {"x-goog-api-key": self.api_key, "Accept": "application/json"}
            url = f"{base}/models"
        else:
            base = (self.base_url or "https://api.deepseek.com").rstrip("/")
            headers = {"Authorization": f"Bearer {self.api_key}", "Accept": "application/json"}
            url = f"{base}/models"
        found: List[str] = []
        page_token = ""
        for _ in range(10):
            params = {"pageToken": page_token} if page_token else None
            response = requests.get(url, headers=headers, params=params, proxies=proxies, timeout=20)
            response.raise_for_status()
            payload = response.json()
            rows = payload.get("models" if self.provider == "gemini" else "data", [])
            if not isinstance(rows, list):
                raise ValueError("模型列表响应格式不正确")
            for row in rows:
                if not isinstance(row, dict):
                    continue
                if self.provider == "gemini" and "generateContent" not in row.get("supportedGenerationMethods", []):
                    continue
                model = str(row.get("name" if self.provider == "gemini" else "id") or "")
                model = model.removeprefix("models/")
                if model and model not in found:
                    found.append(model)
            page_token = str(payload.get("nextPageToken") or "") if self.provider == "gemini" else ""
            if not page_token:
                break
        return sorted(found)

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

    @staticmethod
    def _log_warn(msg: str) -> None:
        try:
            from app.log import logger  # type: ignore

            logger.warn(msg)
        except Exception:
            pass

    @staticmethod
    def _build_gemini_config():
        try:
            from google.genai import types  # type: ignore

            off_threshold = getattr(types.HarmBlockThreshold, "OFF", types.HarmBlockThreshold.BLOCK_NONE)
            cats = [
                types.HarmCategory.HARM_CATEGORY_HARASSMENT,
                types.HarmCategory.HARM_CATEGORY_HATE_SPEECH,
                types.HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT,
                types.HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT,
            ]
            return types.GenerateContentConfig(
                safety_settings=[types.SafetySetting(category=c, threshold=off_threshold) for c in cats]
            )
        except Exception:
            return None

    def _translate_gemini(self, prompt: str) -> str:
        if not self.api_key:
            self.last_ai_error = "missing_api_key"
            return ""
        http_client = None
        try:
            import httpx
            from google import genai  # type: ignore

            http_opts: Dict[str, object] = {}
            if self.base_url:
                http_opts["base_url"] = self.base_url
            if self.proxy:
                http_client = httpx.Client(proxy=self.proxy, timeout=30)
                http_opts["httpx_client"] = http_client
            client = genai.Client(api_key=self.api_key, http_options=http_opts or None)
            cfg_obj = self._build_gemini_config()
            kwargs: Dict[str, object] = {"model": self.model, "contents": prompt}
            if cfg_obj is not None:
                kwargs["config"] = cfg_obj
            resp = client.models.generate_content(**kwargs)
            txt = (getattr(resp, "text", None) or "").strip()
            if is_ai_refusal(txt):
                self.last_ai_error = "safety_refusal"
                return ""
            if txt:
                self.last_ai_error = ""
                return txt

            pf = getattr(resp, "prompt_feedback", None)
            block_reason = getattr(pf, "block_reason", None) if pf is not None else None
            cands = getattr(resp, "candidates", None) or []
            finish_reason = getattr(cands[0], "finish_reason", None) if cands else None
            if block_reason:
                reason = f"blocked:{block_reason}"
            elif finish_reason:
                reason = f"finish:{finish_reason}"
            else:
                reason = "empty_response"
            self.last_ai_error = reason
            self._log_warn(f"[JavOrganizer] Gemini 未返回译文 ({self.model}): {reason}")
            return ""
        except Exception as e:
            err = f"{type(e).__name__}: {str(e)[:120]}"
            self.last_ai_error = err
            self._log_warn(f"[JavOrganizer] Gemini 调用异常 ({self.model}): {err}")
            return ""
        finally:
            if http_client is not None:
                try:
                    http_client.close()
                except Exception:
                    pass

    def _translate_openai(self, prompt: str) -> str:
        if not self.api_key:
            return ""
        try:
            import httpx
            from openai import OpenAI  # type: ignore

            http_client = httpx.Client(proxy=self.proxy, timeout=30) if self.proxy else None
            client = OpenAI(
                api_key=self.api_key,
                base_url=self.base_url or "https://api.deepseek.com",
                http_client=http_client,
            )
            resp = client.chat.completions.create(
                model=self.model or "deepseek-chat",
                messages=[
                    {"role": "system", "content": "你是一个专业的日本影视元数据与字幕翻译助手，只输出翻译后的简体中文结果，不要添加任何多余解释。"},
                    {"role": "user", "content": prompt},
                ],
                temperature=0.3,
            )
            message = resp.choices[0].message
            out = (message.content or "").strip()
            if getattr(message, "refusal", None) or is_ai_refusal(out):
                self.last_ai_error = "safety_refusal"
                return ""
            self.last_ai_error = "" if out else "empty_response"
            return out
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

    def translate_title_and_plot(
        self,
        title: str,
        plot: str = "",
        fallback_google_on_block: bool = False,
    ) -> Tuple[str, str, bool]:
        """Translate title and optional plot in one structured AI JSON request. Returns (title_zh, plot_zh, used_ai)."""
        src_title = (title or "").strip()
        src_plot = (plot or "").strip()
        want_plot = bool(src_plot and self.plot_translate_mode == "follow_ai")

        if self.provider not in ("gemini", "openai") or not self.api_key or not src_title:
            if fallback_google_on_block and src_title:
                t_g = to_simplified(self._translate_google(src_title) or "")
                p_g = to_simplified(self._translate_google(src_plot) or "") if want_plot else ""
                if t_g:
                    return t_g, p_g, False
            return "", "", False

        payload: Dict[str, str] = {"title": src_title}
        if want_plot:
            payload["plot"] = src_plot
        prompt = (
            "你是一个专业的日本影视元数据翻译助手。请将下面 JSON 中的日文/外文字段准确、自然地翻译为流畅的简体中文"
            "（女优姓名请使用中文常见写法如“凉森玲梦”，不要音译为英文拼音），"
            "严格返回相同键名的纯 JSON 对象，不要包含 Markdown 代码块或任何解释：\n"
            + json.dumps(payload, ensure_ascii=False)
        )
        raw = self._translate_gemini(prompt) if self.provider == "gemini" else self._translate_openai(prompt)
        if raw:
            cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.IGNORECASE)
            try:
                obj = json.loads(cleaned)
                if isinstance(obj, dict) and str(obj.get("title") or "").strip():
                    out_title = to_simplified(str(obj.get("title") or "").strip())
                    out_plot = to_simplified(str(obj.get("plot") or "").strip()) if want_plot else ""
                    if is_ai_refusal(out_title):
                        raise ValueError("AI title was not translated")
                    if is_ai_refusal(out_plot):
                        out_plot = ""
                    if want_plot and not out_plot:
                        p_raw = self._translate_gemini(f"将以下日本成人影片剧情简介精准翻译为自然流畅的简体中文，只输出译文：\n{src_plot}") if self.provider == "gemini" else self._translate_openai(f"将以下日本成人影片剧情简介精准翻译为自然流畅的简体中文，只输出译文：\n{src_plot}")
                        out_plot = to_simplified(p_raw) if p_raw else ""
                        if not out_plot and fallback_google_on_block:
                            out_plot = to_simplified(self._translate_google(src_plot) or "")
                    return out_title, out_plot, True
            except Exception:
                pass

        # Single-request fallback per field (only returns True if AI succeeded, never Google Translate)
        t_prompt = f"将以下日本成人影片标题精准翻译为自然流畅的简体中文（女优名用中文），只输出译文：\n{src_title}"
        t_raw = self._translate_gemini(t_prompt) if self.provider == "gemini" else self._translate_openai(t_prompt)
        if not t_raw:
            if fallback_google_on_block:
                t_g = to_simplified(self._translate_google(src_title) or "")
                p_g = to_simplified(self._translate_google(src_plot) or "") if want_plot else ""
                if t_g:
                    return t_g, p_g, False
            return "", "", False
        out_title = to_simplified(t_raw)
        out_plot = ""
        if want_plot:
            p_prompt = f"将以下日本成人影片剧情简介精准翻译为自然流畅的简体中文，只输出译文：\n{src_plot}"
            p_raw = self._translate_gemini(p_prompt) if self.provider == "gemini" else self._translate_openai(p_prompt)
            out_plot = to_simplified(p_raw) if p_raw else ""
            if not out_plot and fallback_google_on_block:
                out_plot = to_simplified(self._translate_google(src_plot) or "")
        return out_title, out_plot, True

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

