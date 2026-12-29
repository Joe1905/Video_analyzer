#!/usr/bin/env python3
"""Offline browser regression for ID selection and renamed product labels."""

from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from playwright.sync_api import sync_playwright

import proxy_pool
import tiktok_studio_publish as publish


def main() -> None:
    product_id = "1732591319412675493"
    label = "Rechargeable RC Bulldozer"
    with TemporaryDirectory() as directory, patch.object(proxy_pool, "DATA_DIR", Path(directory)), patch.object(
        proxy_pool, "DB_PATH", Path(directory) / "proxy_pool.sqlite"
    ), sync_playwright() as playwright:
        proxy_pool.create_product({"product_id": product_id, "product_name": "pop工程车"})
        now = proxy_pool.now_iso()
        with proxy_pool.connect() as conn:
            pool = conn.execute("INSERT INTO proxy_profiles(name, created_at, updated_at) VALUES ('pool', ?, ?)", (now, now)).lastrowid
            account = conn.execute(
                "INSERT INTO tiktok_accounts(username, proxy_profile_id, created_at, updated_at) VALUES ('test', ?, ?, ?)",
                (pool, now, now),
            ).lastrowid
            conn.execute(
                "INSERT INTO publish_assets(id, account_id, original_name, stored_path, created_at) VALUES ('asset', ?, 'test.mp4', 'test.mp4', ?)",
                (account, now),
            )
            for status in ("queued", "product_link_failed"):
                conn.execute(
                    """INSERT INTO publish_jobs(id, account_id, proxy_profile_id, asset_id, product_link, status, scheduled_at, created_at, updated_at)
                       VALUES (?, ?, ?, 'asset', ?, ?, ?, ?, ?)""",
                    (status, account, pool, product_id, status, now, now, now),
                )
        assert proxy_pool.delete_product(product_id)["products"] == []
        jobs = publish.list_jobs(account)["jobs"]
        assert {(job["status"], job["product_link"]) for job in jobs} == {
            ("queued", product_id), ("product_link_failed", product_id)
        }
        browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
        page = browser.new_page()
        page.route("**/*", lambda route: route.abort())
        try:
            for default_name, linked_name in (
                (label, label),
                ("360° Spinning Lightsaber Toy,", "360 Spinning Lightsaber Toy"),
                ("360°Spinning Toy, Red & Blue X Pack", "360 Spinning Toy Red Blue X Pa"),
                ("360° Spinning Toy, Red & Blue XXL Pack", "360 Spinning Toy Red Blue XXL"),
                ("A＋B+C＄D$E＜F>G｜H~I_J", "A B C D E F G H I J"),
                ("【新品】套装、红－蓝…モデル／２", "新品 套装 红 蓝 モデル ２"),
                ("  Café\tCafe\u0301\u00a0— العربية؛١٢𐄀ไทย   ", "Café Cafe\u0301 العربية ١٢ ไทย"),
                ("1234567890123456789012345678𠮷X", "1234567890123456789012345678𠮷"),
                ("12345678901234567890123456789𠮷", "12345678901234567890123456789"),
                ("  ，、…—° ＋$¥￥！？ ", ""),
            ):
                caption = f"Video caption: {default_name} #Keep-Topic"
                page.set_content(f"""
                    <p>{escape(linked_name)}</p>
                    <div id="caption" contenteditable="true">{escape(caption)}</div>
                    <button onclick="document.querySelector('[role=dialog]').hidden=false">Add link</button>
                    <div role="dialog" hidden>
                      <h2>Add product links</h2>
                      <table><tr><td>{product_id}0</td><td>Wrong product</td></tr>
                      <tr><td>{product_id}</td><td><input type="radio"></td></tr></table>
                      <button onclick="document.querySelector('#detail').hidden=false">Next</button>
                      <div id="detail" hidden>
                        <p>Product name will appear on your video</p>
                        <p id="original-name">{escape(default_name)}</p>
                        <input id="product-name" value="{escape(default_name)}" maxlength="30">
                        <button onclick="document.body.dataset.addClicked='true';
                          const name=document.querySelector('#product-name').value;
                          if(!name || name.includes('°') || name.length > 30) return;
                          document.querySelector('[role=dialog]').hidden=true;
                          const tag=document.createElement('span');
                          tag.id='linked-name';
                          tag.textContent=name;
                          document.body.appendChild(tag)">Add</button>
                      </div>
                    </div>
                """)
                input_box = page.locator("#product-name")
                assert input_box.input_value() == default_name
                if linked_name:
                    assert publish._add_product_link(page, jobs[0]["product_link"], Path(directory)) is False
                    assert input_box.input_value() == linked_name
                    assert page.locator("#linked-name").text_content() == linked_name
                    assert page.get_by_text(linked_name, exact=True).filter(visible=True).count() == 2
                    print(f"PASS: {default_name!r} -> filled and confirmed {input_box.input_value()!r}")
                else:
                    try:
                        publish._add_product_link(page, jobs[0]["product_link"], Path(directory))
                    except publish.ManualReviewRequired as exc:
                        assert "没有可用的默认商品名称" in str(exc)
                    else:
                        raise AssertionError("Punctuation-only product name did not require review")
                    assert input_box.input_value() == default_name
                    assert page.locator("body").get_attribute("data-add-clicked") is None
                    print(f"PASS: {default_name!r} -> empty, Add untouched")
                assert page.locator("input[type=radio]").is_checked()
                assert page.locator("#original-name").text_content() == default_name
                assert page.locator("#caption").text_content() == caption

            # An existing description, hidden label, or shared title prefix is not a new binding.
            page.set_content(f"<p>{label}</p><span hidden>{label}</span><p>{label} OTHER</p>")
            assert publish._wait_for_linked_product(page, label, 10, previous_count=1) is None
            page.set_content(f'<div contenteditable="true">{label}</div><div role="dialog">{label}</div>')
            assert publish._wait_for_linked_product(page, label, 10) is None
            page.set_content(f'<span title="{label}">Rechargeable RC…</span>')
            assert publish._wait_for_linked_product(page, label, 10) is not None
            page.set_content(f'<span title="{label} OTHER">Rechargeable RC…</span>')
            assert publish._wait_for_linked_product(page, label, 10) is None
            page.set_content(f"<table><tr><td>{product_id}0</td></tr></table>")
            assert publish._find_product_row(page, product_id) is None
            assert publish.list_jobs(account)["jobs"] == jobs
            print("PASS: exact ID binding, sanitized product labels, preserved captions and queued jobs")
        finally:
            browser.close()


if __name__ == "__main__":
    main()
