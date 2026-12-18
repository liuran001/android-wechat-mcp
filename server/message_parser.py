#!/usr/bin/env python3
"""Structured parser for Android WeChat EnMicroMsg message payloads."""
from __future__ import annotations

import hashlib
import html
import os
import re
import xml.etree.ElementTree as ET
from typing import Any

from build_index import extract_group_prefix

KIND_NAMES = {
    1: "text",
    3: "image",
    34: "voice",
    37: "friend_verify",
    42: "contact_card",
    43: "video",
    47: "emoji",
    48: "location",
    49: "app",
    50: "call",
    51: "video_account",
    62: "video",
    10000: "system",
    10002: "system",
}

APP_KIND_NAMES = {
    4: "link",
    5: "link",
    6: "file",
    19: "forward",
    33: "mini_program",
    36: "mini_program",
    51: "video_account",
    52: "video_account",
    53: "video_account",
    54: "video_account",
    55: "video_account",
    56: "video_account",
    57: "quote",
    63: "live",
    2000: "transfer",
    2001: "red_packet",
    2003: "gift",
}


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except Exception:
        return default


def human_size(size: int) -> str:
    size = max(0, int(size or 0))
    for unit, factor in (("GB", 1024**3), ("MB", 1024**2), ("KB", 1024)):
        if size >= factor:
            return f"{size / factor:.1f} {unit}"
    return f"{size} B"


def _xml_root(text: str) -> ET.Element | None:
    start = text.find("<msg")
    if start < 0:
        return None
    try:
        return ET.fromstring(text[start:])
    except ET.ParseError:
        return None


def _children(element: ET.Element | None) -> dict[str, str]:
    if element is None:
        return {}
    return {child.tag: (child.text or "").strip() for child in element}


def _first(element: ET.Element | None, *names: str) -> str:
    values = _children(element)
    for name in names:
        if values.get(name):
            return values[name]
    return ""


def _plain_fragment(text: str, limit: int = 500) -> str:
    if not text:
        return ""
    text = html.unescape(text)
    if re.match(r"^\s*(?:<\?xml|<msg[\s>])", text):
        lowered = text.lower()
        for tag, label in (
            ("<videomsg", "[视频]"),
            ("<img", "[图片]"),
            ("<voicemsg", "[语音]"),
            ("<emoji", "[表情]"),
            ("<location", "[位置]"),
            ("<appmsg", "[链接]"),
        ):
            if tag in lowered:
                return label
        text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit] + ("…" if len(text) > limit else "")


def _candidate(kind: str, relative_path: str, name: str = "", role: str = "original") -> dict[str, str]:
    return {"kind": kind, "relative_path": relative_path, "name": name or os.path.basename(relative_path), "role": role}


def _voice_candidates(img_path: str) -> list[dict[str, str]]:
    if not img_path:
        return []
    base = img_path.rsplit("/", 1)[-1]
    digest = hashlib.md5(base.encode()).hexdigest()
    folder = f"voice2/{digest[:2]}/{digest[2:4]}"
    if base.startswith("amr_"):
        return [
            _candidate("voice", f"{folder}/msg_{base}.amr"),
            _candidate("voice", f"{folder}/{base}.amr"),
            _candidate("voice", f"{folder}/msg_{base}"),
        ]
    if "/" in img_path:
        return [_candidate("voice", img_path)]
    return [_candidate("voice", f"{folder}/{base}")]


def _image_candidates(img_path: str, attrs: dict[str, str]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    raw = img_path
    if raw.startswith("THUMBNAIL_DIRPATH://"):
        raw = raw.split("://", 1)[1]
        role = "thumbnail"
    else:
        role = "original"
    if raw:
        name = raw.rsplit("/", 1)[-1]
        if "/" not in raw:
            folder_name = name[3:] if name.startswith("th_") else name
            out.append(_candidate("image", f"image2/{folder_name[:2]}/{folder_name[2:4]}/{name}", role=role))
            out.append(_candidate("image", f"image2/{name}", role=role))
        else:
            out.append(_candidate("image", raw, role=role))
    md5 = attrs.get("md5", "").lower()
    if re.fullmatch(r"[0-9a-f]{32}", md5):
        out.append(_candidate("image", f"image2/{md5[:2]}/{md5[2:4]}/{md5}.jpg", role="original"))
        out.append(_candidate("image", f"image2/{md5}", role="original"))
    # De-duplicate while preserving the most relevant order.
    return list({item["relative_path"]: item for item in out}.values())


def _video_candidates(img_path: str, is_group: bool) -> list[dict[str, str]]:
    if not img_path:
        return []
    base = img_path.rsplit("/", 1)[-1]
    if "/" in img_path:
        return [_candidate("video", img_path)]
    suffix = "chatroom" if is_group else ""
    return [
        _candidate("video", f"video/{base}.mp4"),
        _candidate("video", f"video/{base}{suffix}.mp4"),
        _candidate("image", f"video/{base}.jpg", role="cover"),
        _candidate("image", f"video/{base}{suffix}.jpg", role="cover"),
    ]


def _emoji_candidates(raw: str, attrs: dict[str, str]) -> list[dict[str, str]]:
    md5 = attrs.get("md5", "").lower()
    if not re.fullmatch(r"[0-9a-f]{32}", md5):
        match = re.search(r"(?<![0-9a-f])([0-9a-f]{32})(?![0-9a-f])", raw.lower())
        md5 = match.group(1) if match else ""
    if not md5:
        return []
    return [
        _candidate("emoji", f"emoji/{md5}"),
        _candidate("emoji", f"emoji/{md5}.gif"),
        _candidate("emoji", f"emoji/{md5}.webp"),
        _candidate("emoji", f"emoji/{md5}.png"),
    ]


def _file_candidates(title: str, attach: dict[str, str]) -> list[dict[str, str]]:
    # A title is a display filename, never permission to traverse directories.
    name = title.replace("\\", "_").replace("/", "_").strip()
    if not name or name in (".", ".."):
        return []
    out = [_candidate("file", f"attachment/{name}", name=title)]
    stem, suffix = os.path.splitext(name)
    for i in range(1, 6):
        out.append(_candidate("file", f"attachment/{name}.{i}", name=title))
        out.append(_candidate("file", f"attachment/{name} {i}", name=title))
        out.append(_candidate("file", f"attachment/{name}-{i}", name=title))
        if suffix:
            out.append(_candidate("file", f"attachment/{stem}-{i}{suffix}", name=title))
            out.append(_candidate("file", f"attachment/{stem} ({i}){suffix}", name=title))
    md5 = attach.get("md5", "").lower()
    if re.fullmatch(r"[0-9a-f]{32}", md5):
        out.append(_candidate("file", f"attachment/{md5}", name=title))
    return out


def _parse_forward(data: ET.Element, depth: int = 0, state: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    state = state if state is not None else {"nodes": 0, "truncated": None}
    if depth > 12:
        state["truncated"] = "depth"
        return []
    result: list[dict[str, Any]] = []
    direct = data.findall("./recordinfo/datalist/dataitem")
    for item in direct if direct else data.findall(".//dataitem"):
        if state["nodes"] >= 2000:
            state["truncated"] = "nodes"
            break
        state["nodes"] += 1
        fields = _children(item)
        entry: dict[str, Any] = {
            "datatype": _int(item.attrib.get("datatype")),
            "dataid": item.attrib.get("dataid", ""),
            "source": fields.get("sourcename", ""),
            "time": fields.get("sourcetime", ""),
            "text": _plain_fragment(fields.get("datadesc") or fields.get("datatitle") or fields.get("title") or fields.get("desc") or "", 2000),
        }
        if fields.get("datafmt"):
            entry["format"] = fields["datafmt"]
        if fields.get("filetype"):
            entry["filetype"] = fields["filetype"]
        if fields.get("datasize"):
            entry["size"] = _int(fields["datasize"])
        nested = _normalized_record(item.find("recorditem"))
        if nested is not None:
            entry["items"] = _parse_forward(nested, depth + 1, state)
        result.append(entry)
    if state["truncated"] and depth == 0:
        result.append({"truncated": state["truncated"]})
    return result


def _normalized_record(element: ET.Element | None) -> ET.Element | None:
    if element is None:
        return None
    if element.findall(".//dataitem"):
        return element
    text = element.text or ""
    if "<recordinfo" in text or "<dataitem" in text:
        try:
            return ET.fromstring("<recorditem>" + text + "</recorditem>")
        except ET.ParseError:
            return element
    return element


def _parse_app(root: ET.Element | None, text: str, img_path: str) -> tuple[str, str, dict[str, Any], list[dict[str, str]]]:
    app = root.find("appmsg") if root is not None else None
    fields = _children(app)
    app_type = _int(fields.get("type"))
    kind = APP_KIND_NAMES.get(app_type, "app")
    title = fields.get("title", "")
    desc = fields.get("des") or fields.get("descr") or ""
    details: dict[str, Any] = {"app_type": app_type, "title": title, "description": desc}
    candidates: list[dict[str, str]] = []
    if fields.get("url"):
        details["url"] = fields["url"]
    info = app.find("appinfo") if app is not None else None
    if _first(info, "appname"):
        details["app_name"] = _first(info, "appname")

    if kind == "file":
        attach = _children(app.find("appattach") if app is not None else None)
        size = _int(attach.get("totallen") or fields.get("totallen"))
        md5 = (attach.get("md5") or fields.get("md5") or "").lower()
        ext = attach.get("fileext") or fields.get("fileext") or ""
        details.update({"filename": title, "size": size, "size_text": human_size(size), "extension": ext, "md5": md5})
        candidates = _file_candidates(title, {**fields, **attach})
        summary = f"[文件] {title}" + (f"（{human_size(size)}）" if size else "")
    elif kind == "forward":
        record = _normalized_record(app.find("recorditem") if app is not None else None)
        items = _parse_forward(record) if record is not None else []
        truncated = bool(items and items[-1].get("truncated"))
        details["forward"] = {"items": items, "count": len([x for x in items if not x.get("truncated")]), "truncated": truncated}
        details["preview"] = _plain_fragment(desc, 500)
        summary = f"[聊天记录] {title}" + (f"（{details['forward']['count']} 条）" if items else "")
    elif kind == "quote":
        refer = app.find("refermsg") if app is not None else None
        ref = _children(refer)
        quoted_text = _plain_fragment(ref.get("content", ""), 4000)
        author = ref.get("displayname", "")
        if author in (".", "。", "-"):
            author = ""
        details["quote"] = {
            "reply": title,
            "original": quoted_text,
            "original_sender": author,
            "original_sender_id": ref.get("chatusr", ""),
            "original_time": ref.get("createtime", ""),
            "original_type": ref.get("type", ""),
        }
        summary = title
        if quoted_text:
            summary += f" ｜ 引用{(' ' + author) if author else ''}：{quoted_text}"
    elif kind in ("transfer", "red_packet"):
        amount = ""
        match = re.search(r"<feedesc>\s*(?:<!\[CDATA\[)?\s*[￥¥]?\s*([0-9]+(?:\.[0-9]{1,2})?)", text)
        if match:
            amount = "￥" + match.group(1)
        else:
            match = re.search(r"([0-9]+(?:\.[0-9]{1,2})?)\s*元", desc)
            if match:
                amount = "￥" + match.group(1)
        details["amount"] = amount
        summary = f"[{'转账' if kind == 'transfer' else '红包'}]" + (f" {amount}" if amount else "")
    elif kind == "mini_program":
        weapp = app.find("weappinfo") if app is not None else None
        details["mini_program"] = {
            "name": _first(weapp, "appname", "nickname") or details.get("app_name", ""),
            "username": _first(weapp, "username", "appusername"),
            "path": _first(weapp, "pagepath", "path"),
        }
        summary = f"[小程序] {title}" + (f" {desc}" if desc else "")
    else:
        label = {"link": "链接", "video_account": "视频号", "live": "直播", "gift": "礼物"}.get(kind, "应用消息")
        summary = f"[{label}]" + (f" {title}" if title else "") + (f" {desc}" if desc and desc != title else "")
    return kind, summary.strip(), details, candidates


def parse_message(raw: dict[str, Any]) -> dict[str, Any]:
    raw_type = _int(raw.get("type"))
    msg_type = raw_type & 0xFFFF
    text = str(raw.get("content") or "")
    img_path = str(raw.get("img_path") or "")
    session_id = str(raw.get("session_id") or "")
    sender_id, body = extract_group_prefix(text, msg_type) if session_id.endswith("@chatroom") else (None, text)
    root = _xml_root(body)
    kind = KIND_NAMES.get(msg_type, "unknown")
    details: dict[str, Any] = {}
    candidates: list[dict[str, str]] = []

    if msg_type == 1:
        summary = body
    elif msg_type == 49 or root is not None and root.find("appmsg") is not None:
        kind, summary, details, candidates = _parse_app(root, body, img_path)
    elif msg_type == 3:
        attrs = root.find("img").attrib if root is not None and root.find("img") is not None else {}
        details = {
            "width": _int(attrs.get("cdnthumbwidth") or attrs.get("hdwidth")),
            "height": _int(attrs.get("cdnthumbheight") or attrs.get("hdheight")),
            "bytes": _int(attrs.get("length")),
            "md5": attrs.get("md5", ""),
            "source": "thumbnail" if "THUMBNAIL_DIRPATH" in img_path else "image",
        }
        candidates = _image_candidates(img_path, attrs)
        summary = "[图片]"
    elif msg_type == 34:
        attrs = root.find("voicemsg").attrib if root is not None and root.find("voicemsg") is not None else {}
        duration = _int(attrs.get("voicelength"))
        details = {
            "duration_ms": duration,
            "duration_seconds": round(duration / 1000, 1) if duration else 0,
            "bytes": _int(attrs.get("length")),
            "from_username": attrs.get("fromusername", ""),
            "played": attrs.get("isPlayed", ""),
        }
        transcript = str(raw.get("trans_content") or "").strip()
        if transcript:
            details["transcript"] = transcript
        candidates = _voice_candidates(img_path)
        summary = "[语音]" + (f" {details['duration_seconds']}秒" if duration else "")
    elif msg_type in (43, 62):
        attrs = root.find("videomsg").attrib if root is not None and root.find("videomsg") is not None else {}
        duration = _int(attrs.get("playlength"))
        details = {
            "duration_ms": duration,
            "duration_seconds": round(duration / 1000, 1) if duration else 0,
            "bytes": _int(attrs.get("length")),
            "md5": attrs.get("md5") or attrs.get("videomd5") or "",
        }
        candidates = _video_candidates(img_path, session_id.endswith("@chatroom"))
        summary = "[视频]" + (f" {details['duration_seconds']}秒" if duration else "")
    elif msg_type == 47:
        attrs = root.find("emoji").attrib if root is not None and root.find("emoji") is not None else {}
        details = {"md5": attrs.get("md5", "")}
        candidates = _emoji_candidates(body, attrs)
        if not details["md5"] and candidates:
            details["md5"] = os.path.basename(candidates[0]["relative_path"]).split(".", 1)[0]
        summary = "[表情]"
    elif msg_type == 48:
        attrs = root.find("location").attrib if root is not None and root.find("location") is not None else {}
        details = {
            "latitude": attrs.get("x", ""),
            "longitude": attrs.get("y", ""),
            "label": attrs.get("label", ""),
            "name": attrs.get("poiname", ""),
            "scale": attrs.get("scale", ""),
        }
        summary = "[位置]" + (f" {details['name'] or details['label']}" if details["name"] or details["label"] else "")
    elif msg_type == 37:
        attrs = root.attrib if root is not None else {}
        from_username = attrs.get("fromusername") or attrs.get("username") or attrs.get("encryptusername", "")
        from_nickname = attrs.get("fromnickname") or attrs.get("nickname") or attrs.get("displayname", "")
        verify_content = (
            attrs.get("content") or attrs.get("verifycontent") or attrs.get("verify")
            or attrs.get("message") or ""
        )
        details = {
            "from_username": from_username,
            "from_nickname": from_nickname,
            "content": verify_content,
            "scene": attrs.get("scene", ""),
            "ticket": attrs.get("ticket", ""),
        }
        summary = "[好友申请]"
        if from_nickname or from_username:
            summary += f" {from_nickname or from_username}"
        if verify_content:
            summary += f"：{_plain_fragment(verify_content, 300)}"
    elif msg_type == 42:
        attrs = root.attrib if root is not None else {}
        details = {key: attrs.get(key, "") for key in ("username", "nickname", "alias", "province", "city", "sex", "sign")}
        summary = "[名片]" + (f" {details['nickname']}" if details["nickname"] else "")
    elif msg_type == 50:
        node = root.find("voipmsg") if root is not None else None
        attrs = node.attrib if node is not None else {}
        fields = _children(node)
        details = {
            "status": attrs.get("status") or fields.get("status", ""),
            "duration": attrs.get("duration") or fields.get("duration", ""),
            "text": _plain_fragment(fields.get("msg") or fields.get("content") or body, 300),
        }
        summary = "[通话]" + (f" {details['text']}" if details["text"] else "")
    elif msg_type in (10000, 10002):
        node = root.find("revokemsg") if root is not None else None
        if node is not None:
            summary = _plain_fragment(_first(node, "content", "title") or body, 500)
        elif root is not None:
            summary = _plain_fragment(_first(root, "content", "title", "text") or body, 500)
        else:
            summary = body
        details["system"] = True
    else:
        summary = _plain_fragment(body, 500) if body else f"[消息类型 {msg_type}]"

    if raw.get("sender_name"):
        sender_name = str(raw["sender_name"])
    elif raw.get("is_send"):
        sender_name = "我"
    else:
        sender_name = sender_id or session_id
    return {
        "id": _int(raw.get("id") or raw.get("msg_id")),
        "msg_id": _int(raw.get("msg_id") or raw.get("id")),
        "session_id": session_id,
        "sender_id": sender_id or ("me" if raw.get("is_send") else session_id),
        "sender_name": sender_name,
        "timestamp": _int(raw.get("create_time")),
        "raw_type": raw_type,
        "type": msg_type,
        "kind": kind,
        "summary": summary,
        "details": details,
        "candidates": candidates,
    }
