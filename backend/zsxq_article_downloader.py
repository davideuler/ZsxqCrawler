#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""知识星球文章正文下载器。

话题里的「文章」型话题正文托管在 articles.zsxq.com（Angular SPA），
正文需经 zsxq 文章 API 拉取。本下载器把正文持久化到 articles 表，
并在 {group_dir}/articles/ 下落地一份 Markdown，便于离线查看与导出。
"""

import os
import random
import re
import time
from typing import Any, Callable, Dict, List, Optional

import requests

from .zsxq_markdown_exporter import article_content_to_markdown, safe_filename

# 文章正文页。articles.zsxq.com 的文章页是服务端渲染，正文直接内嵌在
# <div class="content ql-editor"> 里。api.zsxq.com/v2/articles/{id} 接口
# 对普通成员返回 code=1030（权限不足），故直接抓 HTML 页面解析正文。
ARTICLE_PAGE_TEMPLATE = "https://articles.zsxq.com/id_{article_id}.html"


class ArticleFetchError(Exception):
    """文章正文拉取失败。"""


class ZSXQArticleDownloader:
    """文章正文下载器：拉取正文 → 存库 → 落地 Markdown。"""

    def __init__(self, crawler, *, articles_dir: Optional[str] = None,
                 download_interval_min: float = 2.0,
                 download_interval_max: float = 6.0,
                 log_callback: Optional[Callable[[str], None]] = None,
                 stop_check_func: Optional[Callable[[], bool]] = None):
        """
        Args:
            crawler: ZSXQInteractiveCrawler 实例，提供 cookie、group_id、db。
            articles_dir: 文章 Markdown 落地目录，默认 {group_dir}/articles。
        """
        self.crawler = crawler
        self.group_id = str(crawler.group_id)
        self.db = crawler.db

        if articles_dir is None:
            from .db_path_manager import get_db_path_manager
            group_dir = get_db_path_manager().get_group_dir(self.group_id)
            articles_dir = os.path.join(group_dir, "articles")
        self.articles_dir = articles_dir
        os.makedirs(self.articles_dir, exist_ok=True)

        self.download_interval_min = download_interval_min
        self.download_interval_max = download_interval_max
        self.log_callback = log_callback
        self.stop_check_func = stop_check_func
        self.session = requests.Session()

    def log(self, message: str):
        if self.log_callback:
            self.log_callback(message)
        else:
            print(message)

    def is_stopped(self) -> bool:
        return bool(self.stop_check_func and self.stop_check_func())

    def _article_page_headers(self) -> Dict[str, str]:
        """文章页请求头：复用爬虫的反检测头，但按浏览器导航文档场景调整。"""
        headers = self.crawler.get_stealth_headers()
        headers["Accept"] = (
            "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
        )
        headers["Sec-Fetch-Dest"] = "document"
        headers["Sec-Fetch-Mode"] = "navigate"
        headers["Sec-Fetch-Site"] = "none"
        headers["Referer"] = "https://articles.zsxq.com/"
        headers.pop("Origin", None)
        headers.pop("X-Requested-With", None)
        return headers

    @staticmethod
    def _extract_balanced_div(html: str, open_tag_pattern: str) -> Optional[str]:
        """从 html 中提取首个匹配 open_tag_pattern 的 <div> 的内层内容（支持嵌套）。"""
        start_match = re.search(open_tag_pattern, html, re.IGNORECASE)
        if not start_match:
            return None
        inner_start = start_match.end()
        depth = 1
        for tag in re.finditer(r"<(/?)div\b", html[inner_start:], re.IGNORECASE):
            depth += -1 if tag.group(1) else 1
            if depth == 0:
                return html[inner_start:inner_start + tag.start()]
        return html[inner_start:]

    # 文章页可能用不同编辑器渲染同一正文，按优先级依次尝试。
    _CONTENT_DIV_CLASSES = ("content ql-editor", "milkdown-preview", "tiptap-preview")

    @classmethod
    def _extract_from_page(cls, html: str) -> Dict[str, Optional[str]]:
        """从文章页 HTML 中提取正文与标题。"""
        content = None
        for cls_name in cls._CONTENT_DIV_CLASSES:
            candidate = cls._extract_balanced_div(
                html, r'<div\s+class="' + re.escape(cls_name) + r'">'
            )
            if candidate and candidate.strip():
                content = candidate
                break
        title = None
        title_match = re.search(
            r'<h1\s+class="title[^"]*"[^>]*>(.*?)</h1>', html, re.IGNORECASE | re.DOTALL
        )
        if title_match:
            title = re.sub(r"<[^>]+>", "", title_match.group(1)).strip()
        return {"content": content, "title": title}

    def fetch_article(self, article_id: str) -> Dict[str, Optional[str]]:
        """拉取单篇文章正文。返回 {content, title}；失败抛 ArticleFetchError。"""
        if not article_id:
            raise ArticleFetchError("缺少 article_id")

        url = ARTICLE_PAGE_TEMPLATE.format(article_id=article_id)
        try:
            response = self.session.get(
                url, headers=self._article_page_headers(), timeout=30
            )
        except Exception as e:
            raise ArticleFetchError(f"请求异常: {e}") from e

        if response.status_code != 200:
            raise ArticleFetchError(f"HTTP {response.status_code}: {response.text[:200]}")

        html_text = response.text
        if "页面未找到" in html_text and "content ql-editor" not in html_text:
            raise ArticleFetchError("文章页未找到（链接失效或无权访问）")

        extracted = self._extract_from_page(html_text)
        if not extracted.get("content"):
            raise ArticleFetchError("未能从文章页提取正文（页面结构可能已变化）")
        return extracted

    # 匹配正文 HTML 里的图片地址（双/单引号皆可）。
    _IMG_SRC_RE = re.compile(r"""<img\b[^>]*?\bsrc=["']([^"']+)["']""", re.IGNORECASE)

    def _cache_content_images(self, content_html: str) -> int:
        """把正文中的图片下载到群组本地图片缓存，返回成功数量。

        缓存目录与话题图片共用（{group_dir}/images），可被
        /api/groups/{group_id}/images/{filename} 直接读取。
        """
        urls = {
            u for u in self._IMG_SRC_RE.findall(content_html or "")
            if u.startswith("http")
        }
        if not urls:
            return 0

        from .image_cache_manager import get_image_cache_manager
        manager = get_image_cache_manager(self.group_id)
        ok = 0
        for url in urls:
            if self.is_stopped():
                break
            success, _path, err = manager.download_and_cache(url)
            if success:
                ok += 1
            else:
                self.log(f"   ⚠️ 文章图片下载失败: {url} - {err}")
        self.log(f"   🖼️ 文章图片已缓存 {ok}/{len(urls)}")
        return ok

    def _write_local_markdown(self, article_row: Dict[str, Any],
                              content_html: str, title: str) -> str:
        """把文章正文落地为 Markdown 文件，返回本地路径。"""
        article_id = article_row.get("article_id") or str(article_row.get("topic_id"))
        stem = safe_filename(f"{article_id}_{title or article_row.get('title') or ''}")
        local_path = os.path.join(self.articles_dir, f"{stem}.md")

        body = article_content_to_markdown(content_html)
        heading = title or article_row.get("title") or article_id
        source = article_row.get("article_url") or article_row.get("inline_article_url") or ""
        parts = [f"# {heading}", ""]
        if source:
            parts.append(f"> 原文链接：<{source}>")
            parts.append("")
        parts.append(body)
        with open(local_path, "w", encoding="utf-8") as f:
            f.write("\n".join(parts).strip() + "\n")
        return local_path

    def download_article(self, article_row: Dict[str, Any],
                         force: bool = False) -> str:
        """下载单篇文章：拉正文 → 存库 → 落地 md。

        返回 'downloaded' / 'skipped' / 'failed'。
        """
        topic_id = article_row.get("topic_id")
        article_id = article_row.get("article_id")
        title = article_row.get("title") or ""

        if not force and article_row.get("content") \
                and article_row.get("download_status") == "downloaded":
            self.log(f"   ⏭️ 已下载，跳过: {title}")
            return "skipped"

        if not article_id:
            self.log(f"   ⚠️ 话题 {topic_id} 无 article_id，无法下载正文")
            self.db.mark_article_status(topic_id, "failed")
            return "failed"

        try:
            fetched = self.fetch_article(article_id)
            content_html = fetched["content"] or ""
            fetched_title = fetched.get("title") or title
            self._cache_content_images(content_html)
            local_path = self._write_local_markdown(article_row, content_html, fetched_title)
            self.db.update_article_content(
                topic_id, content_html,
                content_format="html", local_path=local_path, status="downloaded"
            )
            self.log(f"   ✅ 文章正文已保存: {fetched_title} -> {local_path}")
            return "downloaded"
        except ArticleFetchError as e:
            self.log(f"   ❌ 文章下载失败: {title} - {e}")
            self.db.mark_article_status(topic_id, "failed")
            return "failed"
        except Exception as e:
            self.log(f"   ❌ 文章下载异常: {title} - {e}")
            self.db.mark_article_status(topic_id, "failed")
            return "failed"

    def download_articles_batch(self, status_filter: str = "pending",
                                max_articles: Optional[int] = None,
                                force: bool = False) -> Dict[str, int]:
        """批量下载文章正文。"""
        articles: List[Dict[str, Any]] = self.db.get_articles_for_download(
            status_filter=status_filter, limit=max_articles
        )
        stats = {"total": len(articles), "downloaded": 0, "skipped": 0, "failed": 0}

        if not articles:
            self.log(f"📭 没有状态为 '{status_filter}' 的文章")
            return stats

        self.log(f"📥 开始下载 {len(articles)} 篇文章正文...")
        for i, article_row in enumerate(articles, 1):
            if self.is_stopped():
                self.log("🛑 文章下载任务被停止")
                break

            self.log(f"【{i}/{len(articles)}】{article_row.get('title') or article_row.get('article_id')}")
            result = self.download_article(article_row, force=force)
            stats[result] = stats.get(result, 0) + 1

            if result == "downloaded" and i < len(articles):
                delay = random.uniform(self.download_interval_min, self.download_interval_max)
                self.log(f"   ⏱️ 间隔 {delay:.1f} 秒...")
                time.sleep(delay)

        self.log(
            f"🎉 文章下载完成: 成功 {stats['downloaded']}, "
            f"跳过 {stats['skipped']}, 失败 {stats['failed']}"
        )
        return stats

    def close(self):
        try:
            self.session.close()
        except Exception:
            pass
