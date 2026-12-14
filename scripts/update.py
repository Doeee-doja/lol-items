#!/usr/bin/env python3
"""抓取 LUM.GG 英雄联盟装备列表，生成图标、JSON、CSV 和 README。"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

SOURCE_URL = "https://lum.gg/zh-cn/lol/items"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
ROOT = Path(__file__).resolve().parent.parent


def make_session() -> requests.Session:
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})
    retry = Retry(
        total=4,
        backoff_factor=0.8,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset(["GET"]),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=8, pool_maxsize=8)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def fetch_text(session: requests.Session, url: str) -> str:
    response = session.get(url, timeout=(20, 90))
    response.raise_for_status()
    return response.text


def parse_items(html: str) -> tuple[list[dict], list[tuple[str, int]], str, str, str]:
    soup = BeautifulSoup(html, "html.parser")
    cards = soup.select("a[data-item-tip][href^='/zh-cn/lol/items/']")
    if not cards:
        raise RuntimeError("页面中未找到装备列表，LUM.GG 页面结构可能已经变化。")

    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    version_match = re.search(r"(\d+\.\d+)版本", title)

    items: list[dict] = []
    category_counts: Counter[str] = Counter()
    category_order: list[str] = []
    seen_ids: set[str] = set()
    icon_version = ""

    for card in cards:
        item_id = str(card.get("data-item-tip", "")).strip()
        if not item_id:
            raise RuntimeError("发现缺少物品 ID 的装备条目。")
        if item_id in seen_ids:
            raise RuntimeError(f"发现重复的物品 ID：{item_id}")
        seen_ids.add(item_id)

        name_el = card.find("b")
        name = name_el.get_text(" ", strip=True) if name_el else ""
        if not name:
            raise RuntimeError(f"物品 {item_id} 缺少中文名称。")

        heading = card.find_previous("h2")
        heading_text = heading.get_text(" ", strip=True) if heading else ""
        category = re.sub(r"\s+\d+$", "", heading_text).strip() or "未分类"
        if category not in category_order:
            category_order.append(category)
        category_counts[category] += 1

        icon_img = card.find("img", src=re.compile(r"/img/item/"))
        icon_url = icon_img.get("src", "") if icon_img else ""
        if not icon_url.startswith("http"):
            raise RuntimeError(f"物品 {item_id} 缺少图标地址。")
        if not icon_version:
            version_from_icon = re.search(r"/cdn/([^/]+)/img/item/", icon_url)
            if version_from_icon:
                icon_version = version_from_icon.group(1)

        small = card.find("small")
        price_text = small.get_text(" ", strip=True) if small else ""
        price_digits = re.sub(r"\D", "", price_text)

        slug = str(card.get("href", "")).rsplit("/", 1)[-1]
        safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", name)
        safe_name = re.sub(r"\s+", "-", safe_name).strip(" .-")
        icon_path = f"icons/{item_id}_{safe_name}.png"

        items.append(
            {
                "id": int(item_id) if item_id.isdigit() else item_id,
                "name": name,
                "category": category,
                "price": int(price_digits) if price_digits else 0,
                "slug": slug,
                "icon": icon_path,
                "sourceUrl": urljoin("https://lum.gg", str(card.get("href", ""))),
                "iconUrl": icon_url,
            }
        )

    categories = [(name, category_counts[name]) for name in category_order]
    game_version = version_match.group(1) if version_match else "未知"
    icon_version = icon_version or "未知"
    return items, categories, game_version, icon_version, title


def download_icons(session: requests.Session, items: list[dict]) -> dict[str, bytes]:
    def download(item: dict) -> tuple[str, bytes]:
        last_error: Exception | None = None
        for attempt in range(1, 6):
            try:
                response = session.get(item["iconUrl"], timeout=(20, 60))
                response.raise_for_status()
                content = response.content
                if not content.startswith(PNG_SIGNATURE):
                    raise RuntimeError(f"{item['name']} 的图标不是有效的 PNG 文件。")
                return item["icon"], content
            except (requests.RequestException, RuntimeError) as error:
                last_error = error
                if attempt < 5:
                    time.sleep(min(2**attempt, 8))
        raise RuntimeError(f"下载 {item['name']} 的图标失败：{last_error}")

    results: dict[str, bytes] = {}
    with ThreadPoolExecutor(max_workers=4) as executor:
        for icon_path, content in executor.map(download, items):
            results[icon_path] = content
    return results


def write_icons(root: Path, items: list[dict], icon_data: dict[str, bytes]) -> None:
    icons_dir = root / "icons"
    icons_dir.mkdir(parents=True, exist_ok=True)
    expected = {Path(item["icon"]).name for item in items}
    for icon_path, content in icon_data.items():
        (root / icon_path).write_bytes(content)
    for old_icon in icons_dir.glob("*.png"):
        if old_icon.name not in expected:
            old_icon.unlink()


def write_data(
    root: Path,
    items: list[dict],
    categories: list[tuple[str, int]],
    game_version: str,
    icon_version: str,
) -> None:
    today = datetime.now().astimezone().date().isoformat()
    document = {
        "source": SOURCE_URL,
        "gameVersion": game_version,
        "iconVersion": icon_version,
        "updatedAt": today,
        "total": len(items),
        "categories": [{"name": name, "count": count} for name, count in categories],
        "items": items,
    }
    (root / "items.json").write_text(
        json.dumps(document, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    with (root / "items.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["编号", "名称", "分类", "价格", "图标文件", "LUM.GG页面", "原图标地址"])
        for item in items:
            writer.writerow(
                [
                    item["id"],
                    item["name"],
                    item["category"],
                    item["price"],
                    item["icon"],
                    item["sourceUrl"],
                    item["iconUrl"],
                ]
            )
    write_readme(root, items, categories, game_version, icon_version, today)


def write_readme(
    root: Path,
    items: list[dict],
    categories: list[tuple[str, int]],
    game_version: str,
    icon_version: str,
    today: str,
) -> None:
    lines: list[str] = [
        "# 英雄联盟装备图鉴（简体中文）",
        "",
        "整理自 [LUM.GG · LOL装备大全](https://lum.gg/zh-cn/lol/items)。"
        "每件装备的图标与中文名称一一对应，可直接浏览，也可通过 JSON / CSV 使用。",
        "",
        f"- 游戏版本：`{game_version}`",
        f"- 图标版本：`{icon_version}`",
        f"- 装备总数：**{len(items)}**",
        f"- 数据更新：{today}",
        "",
        "## 分类",
        "",
        "| 分类 | 数量 |",
        "| :--- | ---: |",
    ]
    for name, count in categories:
        lines.append(f"| {name} | {count} |")

    lines.extend(
        [
            "",
            "## 文件说明",
            "",
            "| 路径 | 说明 |",
            "| :--- | :--- |",
            "| [`icons/`](icons/) | 装备图标，文件名为 `物品ID_装备名称.png` |",
            "| [`items.json`](items.json) | 结构化数据，含分类、价格、页面链接和原图标地址 |",
            "| [`items.csv`](items.csv) | 表格数据，可直接用 Excel 打开 |",
            "| [`scripts/update.py`](scripts/update.py) | 重新抓取并更新本仓库的脚本 |",
            "| [`requirements.txt`](requirements.txt) | 更新脚本依赖 |",
            "",
            "## 装备总览",
            "",
        ]
    )

    for category, _ in categories:
        count = sum(1 for item in items if item["category"] == category)
        lines.extend(
            [
                f"### {category}（{count} 件）",
                "",
                "| 图标 | 装备名称 | 物品ID | 价格 |",
                "| :---: | :--- | ---: | ---: |",
            ]
        )
        for item in items:
            if item["category"] != category:
                continue
            icon = item["icon"]
            name = item["name"]
            lines.append(
                f"| [![{name}]({icon})]({icon}) | **{name}** | `{item['id']}` | {item['price']:,} |"
            )
        lines.append("")

    lines.extend(
        [
            "## 更新数据",
            "",
            "```bash",
            "python -m pip install -r requirements.txt",
            "python scripts/update.py",
            "```",
            "",
            "脚本会重新抓取 LUM.GG 当前页面，并更新 `icons/`、`items.json`、`items.csv` 和本 README。",
            "",
            "## 说明",
            "",
            "- 名称、分类和价格为 LUM.GG 简体中文页面显示的内容。",
            "- 图标由 LUM.GG 列表页所使用的 Riot Data Dragon CDN 地址下载。",
            "- 英雄联盟及相关素材版权归 Riot Games 所有，本仓库仅用于整理与索引公开数据。",
            "",
        ]
    )
    (root / "README.md").write_text(
        "\n".join(lines),
        encoding="utf-8",
        newline="\n",
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT, help="仓库输出目录")
    args = parser.parse_args()
    root = args.root.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)

    session = make_session()
    print(f"抓取列表：{SOURCE_URL}")
    html = fetch_text(session, SOURCE_URL)
    items, categories, game_version, icon_version, title = parse_items(html)
    print(f"页面：{title}")
    print(f"找到 {len(items)} 件装备，游戏版本 {game_version}，图标版本 {icon_version}")

    icon_data = download_icons(session, items)
    write_icons(root, items, icon_data)
    write_data(root, items, categories, game_version, icon_version)
    print(f"完成：{root}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
