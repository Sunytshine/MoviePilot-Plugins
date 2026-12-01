"""Transfer frozen 115 items with positive identity confirmation and no blind replay."""

from pathlib import Path, PurePosixPath
import re


class TransferReview(RuntimeError):
    """Recovery cannot prove that a new write would be safe."""


def safe_cloud_path(path: str) -> PurePosixPath:
    result = PurePosixPath(path)
    if result.root != "/" or ".." in result.parts or "\\" in path or any(ord(c) < 32 for c in path):
        raise ValueError("115 路径必须是有效的绝对路径")
    return result


def source_snapshot(item):
    path = safe_cloud_path(item.path)
    if item.type != "file" or not item.fileid or item.size is None or path.name != item.name:
        raise TransferReview("源文件缺少可核验的 ID、名称或大小")
    return {"path": str(path), "id": str(item.fileid), "size": item.size, "name": path.name}


_LANGUAGES = {
    "chs": "chs", "sc": "chs", "zh-cn": "chs", "zh-hans": "chs", "简体": "chs",
    "cht": "cht", "tc": "cht", "zh-tw": "cht", "zh-hant": "cht", "繁体": "cht",
    "zh": "zh", "en": "en", "eng": "en", "ja": "ja", "jpn": "ja",
    "ko": "ko", "kor": "ko",
}
_SUB_LANGUAGE = re.compile(r"[._ ](" + "|".join(_LANGUAGES) + r")$", re.IGNORECASE)


def match_subtitle(video_path: str, subtitle_path: str):
    """Return a language tag or an empty tag for a same-stem unlabeled subtitle."""
    video = safe_cloud_path(video_path)
    sub = safe_cloud_path(subtitle_path)
    if video.parent != sub.parent or sub.name.startswith("."):
        return None
    if sub.stem.casefold() == video.stem.casefold():
        return ""
    tag = _SUB_LANGUAGE.search(sub.stem)
    if tag and sub.stem[:tag.start()].casefold() == video.stem.casefold():
        return _LANGUAGES[tag.group(1).lower()]
    return None


def _matches(item, path, expected_id, size):
    return bool(item and item.type == "file" and item.fileid and item.size == size
                and str(item.fileid) == expected_id and safe_cloud_path(item.path) == path)


def advance_step(operator, mode, step, save):
    """Persist intent before each mutation. A copy without a verified new ID is never replayed."""
    source = step["source"]
    dest = safe_cloud_path(step["target"])
    state = step.get("state", "ready")
    lookup = operator.get_item_strict
    target = lookup(Path(str(dest)))
    target_id = step.get("target_id") or (source["id"] if mode == "move" else "")
    if target and state != "ready" and target_id and _matches(target, dest, target_id, source["size"]):
        step.update(state="confirmed", target_id=target_id)
        save()
        return target
    if target:
        raise TransferReview("目标同名文件无法确认归属，未覆盖")

    if state != "ready":
        # A move can land under the original name if MP's subsequent rename failed.
        # Only a positively identified original may be renamed, never a same-name stranger.
        intermediate = dest.with_name(source["name"])
        if state == "started" and mode == "move" and intermediate != dest:
            landed = lookup(Path(str(intermediate)))
            if _matches(landed, intermediate, source["id"], source["size"]):
                step["state"] = "renaming"
                save()
                operator.rename(landed, dest.name)
                return advance_step(operator, mode, step, save)
        raise TransferReview("已有执行记录但目标无法核验；请在 115 中检查，插件不会重发")

    src_path = safe_cloud_path(source["path"])
    src = lookup(Path(str(src_path)))
    if not _matches(src, src_path, source["id"], source["size"]):
        raise TransferReview("源文件已变化或消失，未发起转移")
    if src_path.parent == dest.parent:
        raise TransferReview("源和目标在同一目录，未发起转移")
    step["state"] = "started"
    save()
    operation = operator.move_item if mode == "move" else operator.copy_item
    receipt = operation(src, Path(str(dest.parent)), dest.name)
    if mode == "copy" and receipt and receipt.fileid and str(receipt.fileid) != source["id"]:
        if _matches(receipt, dest, str(receipt.fileid), source["size"]):
            step["target_id"] = str(receipt.fileid)
            save()
    return advance_step(operator, mode, step, save)
