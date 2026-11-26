#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
wechat2md —— 微信公众号文章 → Markdown（公式保留为 LaTeX，图片本地化）

用法：
    python wechat2md.py <文章链接> [<链接2> ...] [-o 输出目录]
    python wechat2md.py --html 本地页面.html -o 输出目录     # 离线转换

要点：
1. 公式：文章若由 mdnice 等排版工具生成，HTML 里的 <span data-formula="...">
   存着原始 LaTeX，直接还原成 $...$ / $$...$$；没有该属性的（MathJax 直出 SVG
   或公式图片）会退化为把公式存成 assets/eq-*.svg / *.png 再引用，保证不丢。
2. 图片：按出现顺序下载到 assets/，去重、优先取原图（qpic 的 /0 接口）。
3. 结构：标题层级、段落、有序/无序列表、引用块、表格、代码块、图注、链接。
4. 文首写入 YAML front matter（标题/公众号/作者/发布时间/原文链接）。

依赖：requests、beautifulsoup4、lxml
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import os
import re
import sys
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Set, Tuple

import requests
from bs4 import BeautifulSoup, NavigableString, Tag

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

SKIP_TAGS = {"svg", "path", "g", "rect", "text", "tspan", "defs", "use", "mp-style-type"}
HEADING = {"h1": "#", "h2": "##", "h3": "###", "h4": "####", "h5": "#####", "h6": "######"}

# 公式属性：不同排版工具/版本用的键名
FORMULA_ATTRS = ("data-formula", "data-latex", "data-tex")

WS_RE = re.compile(r"[\s\u00a0\u3000\u200b\ufeff]+")
CMD_TAIL = re.compile(r"\\[a-zA-Z]+$")
# 独立公式块接续判断：右侧以这些符号开头，或左侧以这些符号结尾
CONT_START = re.compile(
    r"^(=|\+|-|<|>|\(|\)|,|\[|\]|\\(le|leq|ge|geq|Rightarrow|Leftrightarrow|to|rightarrow|cdot|times|pm|approx))"
)
CONT_END = re.compile(r"(\\)?(=|\+|-|<|>|,|\\(cdot|times|le|leq|ge|geq))$")


class FetchError(RuntimeError):
    pass


def clean_text(s: str) -> str:
    s = s.replace("\u00a0", " ").replace("\u3000", " ").replace("\u200b", "").replace("\ufeff", "")
    return WS_RE.sub(" ", s)


def sanitize_name(name: str, limit: int = 80) -> str:
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", name or "")
    name = re.sub(r"\s+", " ", name).strip(" .")
    return (name[:limit].rstrip(" .") or "wechat-article")


# --------------------------------------------------------------------------- #
# 抓取
# --------------------------------------------------------------------------- #
def build_session(cookie: Optional[str] = None) -> requests.Session:
    s = requests.Session()
    s.headers.update(
        {
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Referer": "https://mp.weixin.qq.com/",
        }
    )
    if cookie:
        s.headers["Cookie"] = cookie.strip()
    return s


def fetch_html(url: str, session: requests.Session, retries: int = 3) -> str:
    last = ""
    for attempt in range(1, retries + 1):
        try:
            r = session.get(url, timeout=45)
        except requests.RequestException as exc:
            last = f"网络错误：{exc}"
        else:
            text = r.content.decode("utf-8", "replace")
            if "wappoc_appmsgcaptcha" in r.url or "环境异常" in text[:6000]:
                raise FetchError(
                    "微信要求验证（环境异常 / 需要验证）。\n"
                    "  · 先用浏览器打开该链接过一次验证，再重试；\n"
                    "  · 分享链接（/s?__biz=…）更容易被拦，换成浏览器地址栏里的 /s/xxxx 短链；\n"
                    "  · 或从浏览器复制 Cookie，用 --cookie \"k=v; k2=v2\" 传入；\n"
                    "  · 也可以把页面另存为 html，用 --html 本地转换。"
                )
            if "该内容已被发布者删除" in text or "此内容因违规无法查看" in text:
                raise FetchError("文章已被删除或无法访问。")
            if r.status_code == 200 and len(text) > 20000:
                return text
            last = f"HTTP {r.status_code}，页面 {len(text)} 字节，疑似不完整"
        if attempt < retries:
            time.sleep(1.5 * attempt)
    raise FetchError(f"抓取失败：{last}")


# --------------------------------------------------------------------------- #
# 转换
# --------------------------------------------------------------------------- #
@dataclass
class Asset:
    url: str
    path: str          # 相对 md 的路径，如 assets/img-01.png
    alt: str = ""


class Converter:
    def __init__(self, soup: BeautifulSoup, img_map: Dict[str, Asset]):
        self.soup = soup
        self.img_map = img_map
        self.formula_count = 0
        self.svg_count = 0

    # ---------------- 公式 & 行内 ----------------
    @staticmethod
    def formula_of(tag: Tag) -> Optional[str]:
        for attr in FORMULA_ATTRS:
            if tag.has_attr(attr):
                return clean_text(tag[attr]).strip()
        return None

    @staticmethod
    def has_formula_ancestor(tag: Tag) -> bool:
        p = tag.parent
        while isinstance(p, Tag):
            if any(p.has_attr(a) for a in FORMULA_ATTRS):
                return True
            p = p.parent
        return False

    def inline(self, node: Tag, skip: Tuple[str, ...] = ()) -> str:
        parts: List[List[str]] = []
        self._walk_inline(node, parts, set(skip))

        cleaned: List[List[str]] = []
        for kind, val in parts:
            if kind == "t":
                val = clean_text(val)
                if val == "":
                    continue
            cleaned.append([kind, val])

        merged: List[List[str]] = []
        for kind, val in cleaned:
            if kind == "m" and merged and merged[-1][0] == "m":
                left = merged[-1][1]
                glue = " " if CMD_TAIL.search(left) and re.match(r"[a-zA-Z0-9]", val) else ""
                merged[-1][1] = left + glue + val
            else:
                merged.append([kind, val])

        buf = []
        for kind, val in merged:
            buf.append("$" + val + "$" if kind == "m" else val)
        return clean_text("".join(buf)).replace("****", "").strip()

    def _walk_inline(self, node: Tag, out: List[List[str]], skip: Set[str]) -> None:
        for ch in node.children:
            if isinstance(ch, NavigableString):
                out.append(["t", str(ch)])
                continue
            if not isinstance(ch, Tag) or ch.name in SKIP_TAGS or ch.name in skip:
                continue

            tex = self.formula_of(ch)
            if tex is not None:
                if not self.has_formula_ancestor(ch):
                    self.formula_count += 1
                    out.append(["m", self.safe_tex(tex)])
                continue

            name = ch.name
            if name == "br":
                out.append(["t", " "])
            elif name == "img":
                a = self.img_map.get(self.img_key(ch))
                if a:
                    out.append(["t", f"![{a.alt}]({a.path})"])
            elif name in ("strong", "b"):
                inner = self.inline(ch)
                if inner:
                    out.append(["t", f"**{inner}**"])
            elif name in ("em", "i"):
                inner = self.inline(ch)
                if inner:
                    out.append(["t", f"*{inner}*"])
            elif name == "code":
                out.append(["t", "`" + ch.get_text() + "`"])
            elif name == "a":
                inner = self.inline(ch)
                href = self.clean_href(ch.get("href") or "")
                if inner:
                    out.append(["t", f"[{inner}]({href})" if href else inner])
            elif name == "svg":
                # 没有 data-formula 的公式（MathJax 直出）：存成图片
                rel = self.dump_svg(ch)
                if rel:
                    out.append(["t", f"![]({rel})"])
            else:
                self._walk_inline(ch, out, skip)

    @staticmethod
    def safe_tex(tex: str) -> str:
        # 公式里未转义的 $ 会破坏 Markdown 定界符
        return re.sub(r"(?<!\\)\$", r"\\$", tex)

    @staticmethod
    def clean_href(href: str) -> str:
        href = href.strip()
        if href.startswith("//"):
            href = "https:" + href
        href = re.sub(r"[?&]scene=\d+", "", href).replace("#wechat_redirect", "")
        return href

    # ---------------- 图片 / SVG ----------------
    @staticmethod
    def img_key(tag: Tag) -> str:
        return tag.get("data-src") or tag.get("src") or ""

    def dump_svg(self, svg: Tag) -> str:
        assets = getattr(self, "assets_dir", None)
        if not assets:
            return ""
        markup = str(svg)
        if "xmlns=" not in markup.split(">", 1)[0]:
            markup = markup.replace("<svg", '<svg xmlns="http://www.w3.org/2000/svg"', 1)
        digest = hashlib.sha1(markup.encode("utf-8")).hexdigest()[:12]
        rel = f"assets/eq-{digest}.svg"
        path = os.path.join(os.path.dirname(assets), rel.replace("/", os.sep))
        if not os.path.exists(path):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(markup)
        self.svg_count += 1
        return rel

    # ---------------- 块级 ----------------
    def blocks(self, node: Tag) -> List[str]:
        res: List[str] = []
        for ch in node.children:
            if isinstance(ch, NavigableString):
                t = clean_text(str(ch)).strip()
                if t:
                    res.append(t)
                continue
            if not isinstance(ch, Tag) or ch.name in SKIP_TAGS:
                continue

            tex = self.formula_of(ch)
            if tex is not None and ch.name in ("section", "p", "div"):
                self.formula_count += 1
                res.append("$$\n" + self.safe_tex(tex) + "\n$$")
                continue

            name = ch.name
            if name in HEADING:
                txt = self.inline(ch)
                if txt:
                    res.append(f"{HEADING[name]} {txt}")
            elif name == "p":
                if self.text_only_formulas(ch):
                    for t in self.block_formulas(ch):
                        self.formula_count += 1
                        res.append("$$\n" + self.safe_tex(t) + "\n$$")
                else:
                    txt = self.inline(ch)
                    if txt:
                        res.append(txt)
            elif name == "section":
                res.extend(self.blocks(ch))
            elif name in ("ul", "ol"):
                body = self.render_list(ch, 0)
                if body:
                    res.append(body)
            elif name == "blockquote":
                res.append(self.render_blockquote(ch))
            elif name == "pre":
                code = ch.get_text()
                res.append("```\n" + code.strip("\n") + "\n```")
            elif name == "figure":
                res.append(self.render_figure(ch))
            elif name == "img":
                a = self.img_map.get(self.img_key(ch))
                if a:
                    res.append(f"![{a.alt}]({a.path})")
            elif name == "table":
                t = self.render_table(ch)
                if t:
                    res.append(t)
            elif name == "hr":
                res.append("---")
            elif name == "svg":
                rel = self.dump_svg(ch)
                if rel:
                    res.append(f"![]({rel})")
            else:
                if ch.find(["p", "section", "ul", "ol", "blockquote", "figure", "table",
                            "h1", "h2", "h3", "h4", "pre"]):
                    res.extend(self.blocks(ch))
                else:
                    txt = self.inline(ch)
                    if txt:
                        res.append(txt)
        return [b for b in (x.rstrip() for x in res) if b.strip()]

    @staticmethod
    def text_only_formulas(tag: Tag) -> bool:
        if not any(tag.find(attrs={a: True}) for a in FORMULA_ATTRS):
            return False
        if tag.find("img"):
            return False
        for s in tag.find_all(string=True):
            if clean_text(str(s)).strip():
                return False
        return True

    def block_formulas(self, tag: Tag) -> List[str]:
        out = []
        for sp in tag.find_all(True):
            if any(sp.has_attr(a) for a in FORMULA_ATTRS) and not self.has_formula_ancestor(sp):
                tex = self.formula_of(sp)
                if tex:
                    out.append(tex)
        return out

    def render_blockquote(self, node: Tag) -> str:
        inner = self.blocks(node)
        if not inner:
            txt = self.inline(node)
            return "> " + txt if txt else ""
        lines = []
        for i, b in enumerate(inner):
            if i:
                lines.append(">")
            for line in b.split("\n"):
                lines.append("> " + line if line.strip() else ">")
        return "\n".join(lines)

    def render_figure(self, fig: Tag) -> str:
        im = fig.find("img")
        cap = fig.find("figcaption")
        cap_txt = clean_text(cap.get_text(" ", strip=True)) if cap else ""
        if im is None:
            rel = ""
            svg = fig.find("svg")
            if svg is not None:
                rel = self.dump_svg(svg)
            return f"![]({rel})" if rel else ""
        a = self.img_map.get(self.img_key(im))
        if not a:
            return ""
        alt = a.alt or cap_txt
        return f"![{alt}]({a.path})"

    def render_list(self, el: Tag, depth: int) -> str:
        indent = "  " * depth
        lines: List[str] = []
        idx = 0
        for ch in el.children:
            if not isinstance(ch, Tag):
                continue
            if ch.name == "li":
                idx += 1
                marker = f"{idx}. " if el.name == "ol" else "- "
                txt = self.inline(ch, skip=("ul", "ol"))
                lines.append(indent + marker + (txt or ""))
                for sub in ch.find_all(["ul", "ol"], recursive=False):
                    nested = self.render_list(sub, depth + 1)
                    if nested:
                        lines.append(nested)
            elif ch.name in ("ul", "ol"):
                # 微信常见的“嵌套列表与 li 平级”写法
                nested = self.render_list(ch, depth + 1)
                if nested:
                    lines.append(nested)
        return "\n".join(lines)

    def render_table(self, table: Tag) -> str:
        rows = []
        for tr in table.find_all("tr"):
            rows.append([self.inline(td) for td in tr.find_all(["td", "th"])])
        if not rows:
            return ""
        ncol = max(len(r) for r in rows)
        rows = [r + [""] * (ncol - len(r)) for r in rows]
        out = ["| " + " | ".join(rows[0]) + " |", "| " + " | ".join(["---"] * ncol) + " |"]
        out += ["| " + " | ".join(r) + " |" for r in rows[1:]]
        return "\n".join(out)


# --------------------------------------------------------------------------- #
# 图片下载
# --------------------------------------------------------------------------- #
def download_assets(imgs: List[Tag], assets_dir: str, session: requests.Session,
                    verbose: bool = False) -> Dict[str, Asset]:
    os.makedirs(assets_dir, exist_ok=True)
    mapping: Dict[str, Asset] = {}
    seen: Dict[str, str] = {}
    for i, im in enumerate(imgs, 1):
        key = Converter.img_key(im)
        if not key or key in mapping:
            continue
        cap = ""
        fig = im.find_parent("figure")
        if fig is not None and fig.find("figcaption"):
            cap = clean_text(fig.find("figcaption").get_text(" ", strip=True))
        alt = (im.get("alt") or "").strip() or cap or f"图 {i}"

        try:
            path = save_image(key, assets_dir, i, session)
        except Exception as exc:  # noqa: BLE001
            print(f"  ! 图片 {i} 下载失败：{exc}", file=sys.stderr)
            continue
        digest = hashlib.sha1(open(path, "rb").read()).hexdigest()
        if digest in seen:
            mapping[key] = Asset(key, seen[digest], alt)
            continue
        seen[digest] = f"assets/{os.path.basename(path)}"
        mapping[key] = Asset(key, f"assets/{os.path.basename(path)}", alt)
        if verbose:
            print(f"  · 图片 {i} → {os.path.basename(path)}")

    # 内容重复的图片只留一份
    used = {os.path.basename(a.path) for a in mapping.values()}
    for fname in os.listdir(assets_dir):
        if re.match(r"img-\d+\.", fname) and fname not in used:
            try:
                os.remove(os.path.join(assets_dir, fname))
            except OSError:
                pass
    return mapping


def save_image(url: str, assets_dir: str, index: int, session: requests.Session) -> str:
    if url.startswith("//"):
        url = "https:" + url
    if url.startswith("data:"):
        header, _, b64 = url.partition(",")
        raw = base64.b64decode(b64)
        ext = "png" if "png" in header else "jpg"
        path = os.path.join(assets_dir, f"img-{index:02d}.{ext}")
        with open(path, "wb") as f:
            f.write(raw)
        return path

    # qpic 的 /640 是缩略图，/0 是原图
    orig = re.sub(r"/640(?=[?/]|$)", "/0", url, count=1)
    raw, ctype = b"", ""
    for candidate in (orig, url):
        r = session.get(candidate, timeout=60)
        if r.status_code == 200 and len(r.content) > 1000:
            raw, ctype = r.content, (r.headers.get("Content-Type") or "")
            break
    if not raw:
        raise RuntimeError(f"HTTP {r.status_code}")

    ext = "png"
    if "jpeg" in ctype or "jpg" in ctype:
        ext = "jpg"
    elif "webp" in ctype:
        ext = "webp"
    elif "gif" in ctype:
        ext = "gif"
    elif "png" in ctype:
        ext = "png"
    else:
        m = re.search(r"wx_fmt=(\w+)", url)
        if m:
            ext = {"jpeg": "jpg", "png": "png", "gif": "gif", "webp": "webp"}.get(m.group(1), "png")

    path = os.path.join(assets_dir, f"img-{index:02d}.{ext}")
    with open(path, "wb") as f:
        f.write(raw)
    return path


# --------------------------------------------------------------------------- #
# 元信息 & 组装
# --------------------------------------------------------------------------- #
def parse_meta(soup: BeautifulSoup, html: str, url: str) -> Dict[str, str]:
    def meta(prop: str) -> str:
        node = soup.find("meta", attrs={"property": prop}) or soup.find("meta", attrs={"name": prop})
        return (node.get("content") or "").strip() if node else ""

    title = meta("og:title")
    if not title:
        h1 = soup.select_one("#activity-name")
        title = h1.get_text(strip=True) if h1 else ""

    account = ""
    node = soup.select_one("#js_name")
    if node:
        account = node.get_text(strip=True)
    if not account:
        account = meta("og:site_name")

    author = meta("author") or meta("og:article:author")

    published = ""
    for pattern in (
        r'var\s+ct\s*=\s*["\'](\d{9,11})',
        r'"create_time"\s*:\s*"?(\d{9,11})',
        r'var\s+create_time\s*=\s*["\'](\d{9,11})',
    ):
        m = re.search(pattern, html)
        if m:
            published = time.strftime("%Y-%m-%d", time.localtime(int(m.group(1))))
            break

    meta = {"title": title.strip(), "account": account.strip(),
            "author": author.strip(), "published": published, "source": url}
    # 标题形如“1651期 ……”时，顺手记下期号
    m = re.match(r"^(\d{2,5}期)\s+", meta["title"])
    if m:
        meta["issue"] = m.group(1)
    return meta


def yaml_value(v: str) -> str:
    v = v.replace('"', "'")
    risky = (
        v != v.strip()
        or re.search(r":\s", v)
        or " #" in v
        or (v[:1] in "-?:,[]{}#&*!|>'\"%@`")
        or "\n" in v
    )
    return f'"{v}"' if risky else v


def build_markdown(meta: Dict[str, str], body: str) -> str:
    keys = [k for k in ("title", "account", "author", "issue", "published", "source") if meta.get(k)]
    lines = ["---"] + [f"{k}: {yaml_value(meta[k])}" for k in keys] + ["---"]
    return "\n".join(lines) + "\n\n" + body + "\n"


def merge_display_blocks(blocks: List[str]) -> List[str]:
    disp = re.compile(r"^\$\$\n(.*?)\n\$\$$", re.S)

    def cont(left: str, right: str) -> bool:
        return bool(CONT_START.match(right.strip()) or CONT_END.search(left.strip()))

    out: List[str] = []
    for b in blocks:
        m = disp.match(b)
        if m and out:
            prev = disp.match(out[-1])
            if prev and cont(prev.group(1), m.group(1)):
                left, right = prev.group(1), m.group(1).strip()
                glue = " " if CMD_TAIL.search(left) and re.match(r"[a-zA-Z0-9]", right) else ""
                out[-1] = "$$\n" + left + glue + right + "\n$$"
                continue
        out.append(b)
    return out


NUM_PREFIX = re.compile(
    r"^(?:"
    r"[一二三四五六七八九十]{1,3}\s*[、.．]\s*"          # 一、 二、
    r"|[（(]\s*[一二三四五六七八九十\d]{1,2}\s*[）)]\s*"   # （一） (1)
    r"|\d{1,2}\s*[、)）]\s*"                              # 1、 1） 1)
    r"|\d{1,2}\.\s+"                                      # 1. 标题
    r"|[①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳]\s*"                 # ①
    r")"
)


def strip_heading_numbers(blocks: List[str], keep: bool = False) -> List[str]:
    """去掉子标题里作者手写的序号（一、/ 1、/ 1）/ ①）。

    标题层级本身已经由 # ## ### 表达，阅读器（Typora、Word、语雀等）多数还会
    再自动编号；两套数字叠在一起就成了“1.1 一、合肥期末……”，看着很乱。
    这里只摘掉标题开头的那一个序号，标题内容一个字不改。
    """
    if keep:
        return blocks
    out = []
    for b in blocks:
        m = re.match(r"^(#{1,6})(\s+)(.+)$", b, re.S)
        if m:
            text = NUM_PREFIX.sub("", m.group(3), count=1).strip()
            if text:
                b = m.group(1) + m.group(2) + text
        out.append(b)
    return out


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def convert(url: str, outdir: str, session: requests.Session, html: Optional[str] = None,
            verbose: bool = False, keep_html: bool = False, name: Optional[str] = None,
            keep_numbering: bool = False) -> str:
    raw = html if html is not None else fetch_html(url, session)
    soup = BeautifulSoup(raw, "lxml")
    content = soup.select_one("#js_content")
    if content is None:
        raise FetchError("页面里找不到正文容器 #js_content（可能需要验证或页面结构变了）。")

    meta = parse_meta(soup, raw, url)
    if "issue" not in meta:
        h1 = content.find("h1")
        if h1 is not None:
            m = re.match(r"^(\d{2,5}期)\s*", clean_text(h1.get_text(" ", strip=True)))
            if m:
                meta["issue"] = m.group(1)
    title = meta["title"] or "wechat-article"
    folder_name = sanitize_name(name or title)
    doc_dir = os.path.join(outdir, folder_name)
    n = 2
    while os.path.exists(os.path.join(doc_dir, folder_name + ".md")):
        doc_dir = os.path.join(outdir, f"{folder_name} ({n})")
        n += 1
    os.makedirs(doc_dir, exist_ok=True)
    assets_dir = os.path.join(doc_dir, "assets")

    imgs = content.find_all("img")
    img_map = download_assets(imgs, assets_dir, session, verbose)

    conv = Converter(soup, img_map)
    conv.assets_dir = assets_dir
    # 列表项内部多个段落之间补空格，避免“…$求导：…”粘连
    for li in content.find_all("li"):
        for blk in li.find_all(["p", "div", "section"]):
            blk.append(NavigableString(" "))

    body_blocks = conv.blocks(content)
    body_blocks = merge_display_blocks(body_blocks)
    body_blocks = strip_heading_numbers(body_blocks, keep=keep_numbering)
    body = re.sub(r"\n{3,}", "\n\n", "\n\n".join(body_blocks))

    md_path = os.path.join(doc_dir, folder_name + ".md")
    with open(md_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(build_markdown(meta, body))

    if keep_html:
        with open(os.path.join(doc_dir, "source.html"), "w", encoding="utf-8") as f:
            f.write(raw)

    if os.path.isdir(assets_dir) and not os.listdir(assets_dir):
        os.rmdir(assets_dir)

    print(f"✔ {title}")
    print(f"  目录：{os.path.abspath(doc_dir)}")
    print(f"  公式：{conv.formula_count} 段 LaTeX"
          + (f"，{conv.svg_count} 个公式转为 SVG" if conv.svg_count else ""))
    print(f"  图片：{len({a.path for a in img_map.values()})} 张")
    print(f"  字数：{len(body)}")
    return md_path


def normalize_url(text: str) -> str:
    """粘贴进来的链接可能带引号、尖括号、空格、中文句号，或者缺 https://"""
    u = (text or "").strip().strip('"').strip("'").strip()
    u = u.strip("<>").strip()          # Markdown/聊天工具里常见 <https://...>
    u = u.rstrip("。，,;；")
    if u and not re.match(r"^https?://", u, re.I):
        if re.match(r"^(mp\.weixin\.qq\.com|weixin\.qq\.com)/", u, re.I):
            u = "https://" + u
    return u


def ask_batch_mode() -> bool:
    """问一句：只转一篇，还是批量转多篇"""
    while True:
        try:
            ans = input("这次要批量转换多个链接吗？(y/N): ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return False
        if ans in ("y", "yes", "是", "yes!", "1", "y。"):
            return True
        if ans in ("", "n", "no", "否", "0", "n。"):
            return False
        print("  请输入 y 或 n（直接回车 = n）")


STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".last_out")


def load_last_out() -> str:
    try:
        v = open(STATE_FILE, encoding="utf-8").read().strip()
        if v and os.path.isdir(v):
            return v
    except OSError:
        pass
    return ""


def save_last_out(path: str) -> None:
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            f.write(path)
    except OSError:
        pass


def ask_out_dir(default: str) -> str:
    """问一下存到哪。直接回车就用默认值（上次用过的目录，或当前目录）。

    不依赖批处理里的 cd：cd 不带 /d 换不了盘符，路径里有空格还会被截断，
    这些都是“明明 cd 了却还存到老地方”的常见原因。
    """
    default = os.path.abspath(default)
    try:
        ans = input(f"结果保存到哪个目录？（直接回车 = {default}）: ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return default
    if not ans:
        return default

    raw = ans.strip().strip('"').strip("'").strip()
    path = os.path.expandvars(os.path.expanduser(raw))
    if not os.path.isabs(path):
        path = os.path.abspath(path)
    try:
        os.makedirs(path, exist_ok=True)
    except OSError as exc:
        print(f"  这个目录用不了（{exc}），改用 {default}")
        return default
    return path


def read_urls(batch: bool) -> List[str]:
    """从控制台读链接：单篇读一行；批量一行一个、空行结束（同一行多个也能识别）"""
    if batch:
        print("请逐行粘贴链接（同一行多个也行），全部贴完后单独按一次回车开始：")
    else:
        print("请粘贴公众号文章链接，回车开始转换：")

    raw: List[str] = []
    while True:
        try:
            line = input("  > ").strip().strip('"').strip("'")
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not line:
            break
        raw.extend(line.split())
        if not batch:
            break

    urls = [normalize_url(x) for x in raw]
    return [u for u in urls if u]


def main(argv: Optional[List[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass

    ap = argparse.ArgumentParser(
        prog="wechat2md",
        description="微信公众号文章 → Markdown（公式保留为 LaTeX，图片下载到本地）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python wechat2md.py https://mp.weixin.qq.com/s/xxxx\n"
            "  python wechat2md.py <链接1> <链接2> <链接3> -o D:\\文章\n"
            "  python wechat2md.py --html 页面.html -o .\n"
            "  python wechat2md.py <链接> --cookie \"wxuin=...; pass_ticket=...\"\n"
        ),
    )
    ap.add_argument("urls", nargs="*", help="文章链接（可多个，批量转换）")
    ap.add_argument("-o", "--out", default=None,
                    help="输出目录，默认当前目录（双击运行时会在终端里问）")
    ap.add_argument("--html", help="改为转换本地保存的 html 文件")
    ap.add_argument("--name", help="指定输出文件夹/文件名（默认用文章标题）")
    ap.add_argument("--cookie", help="浏览器里复制的 Cookie，用于绕过“环境异常”")
    ap.add_argument("--keep-html", action="store_true", help="把原始 html 一并保存")
    ap.add_argument("--keep-numbering", action="store_true",
                    help="保留标题里手写的“一、”“1、”序号（默认去掉，交给阅读器自动编号）")
    ap.add_argument("-v", "--verbose", action="store_true", help="输出下载细节")
    args = ap.parse_args(argv)

    out_given = args.out is not None
    if not out_given:
        args.out = "."

    if not args.urls and not args.html:
        # 双击运行（无参数）时进入交互模式；管道里没参数则显示帮助
        if sys.stdin is not None and sys.stdin.isatty():
            batch = ask_batch_mode()
            args.urls = read_urls(batch)
            if not args.urls:
                print("没有输入链接，已退出。")
                return 2
            if not out_given:
                args.out = ask_out_dir(load_last_out() or os.getcwd())
        else:
            ap.print_help()
            return 2

    session = build_session(args.cookie)
    os.makedirs(args.out, exist_ok=True)

    if args.html:
        html = open(args.html, encoding="utf-8", errors="replace").read()
        src = args.urls[0] if args.urls else "file://" + os.path.abspath(args.html)
        try:
            convert(src, args.out, session, html=html, verbose=args.verbose,
                    keep_html=args.keep_html, name=args.name,
                    keep_numbering=args.keep_numbering)
        except Exception as exc:  # noqa: BLE001
            print(f"✘ {exc}", file=sys.stderr)
            return 1
        return 0

    urls = [normalize_url(u) for u in args.urls]
    # 批量时同一链接贴两遍很常见，去掉重复的（保留首次出现的顺序）
    seen: Set[str] = set()
    uniq: List[str] = []
    for u in urls:
        if u.lower() in seen:
            continue
        seen.add(u.lower())
        uniq.append(u)
    if len(uniq) != len(urls):
        print(f"（已忽略 {len(urls) - len(uniq)} 个重复链接）")
    urls = uniq

    total = len(urls)
    ok = 0
    failed: List[Tuple[str, str]] = []
    if total > 1:
        print(f"共 {total} 个链接，开始批量转换…")

    for i, url in enumerate(urls, 1):
        if total > 1:
            print(f"\n[{i}/{total}] {url}")
        if not re.match(r"^https?://", url, re.I):
            msg = "不是有效链接（需要以 https:// 开头的文章链接）"
            print(f"✘ {msg}", file=sys.stderr)
            failed.append((url or "(空)", msg))
            continue
        try:
            convert(url, args.out, session, verbose=args.verbose,
                    keep_html=args.keep_html, name=args.name,
                    keep_numbering=args.keep_numbering)
            ok += 1
        except Exception as exc:  # noqa: BLE001
            print(f"✘ {exc}", file=sys.stderr)
            failed.append((url, str(exc).splitlines()[0]))
        if i < total:
            time.sleep(1.2)          # 批量时稍微歇一下，少触发微信风控

    print(f"\n完成 {ok}/{total}")
    if ok:
        out_abs = os.path.abspath(args.out)
        save_last_out(out_abs)
        print(f"结果都在：{out_abs}")
    if failed and total > 1:
        print("失败清单：")
        for url, why in failed:
            print(f"  ✘ {url}")
            print(f"    {why}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
