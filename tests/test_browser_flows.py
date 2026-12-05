"""
ブラウザを使った結合テスト

偽の楽天サイト（tests/fake_rakuten.py）に対して、本番のログイン処理・ROOM投稿処理をそのまま動かす。
実際の楽天にはアクセスしない。
"""
import asyncio
from pathlib import Path

import pytest
from playwright.async_api import async_playwright

import browser_manager
import rakuten_login
from rakuten_login import complete_login_form, login_to_rakuten
from room_posting import PostResult, is_already_collected, is_not_postable_page, post_item_to_room
from tests.fake_rakuten import (
    COLLECT_PAGE, DELETED_ITEM_CODE, DELETED_ITEM_URL, ITEM_CODE, ITEM_URL, KOBO_ITEM_CODE, KOBO_ITEM_URL,
    MY_RAKUTEN_URL, NOT_POSTABLE_PAGE, SHARE_MENU_ITEM_CODE, SHARE_MENU_ITEM_URL,
    FakeRakutenState, fake_rakuten_browser,
)


def read_log(test_logger) -> str:
    return Path(test_logger.log_file).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# パスキーのキャンセル
# ---------------------------------------------------------------------------

def credentials_get_js(options: str) -> str:
    """navigator.credentials.get の結果（成功 or 例外名: メッセージ）を返すJS"""
    return f"""async () => {{
      try {{ await navigator.credentials.get({options}); return 'resolved'; }}
      catch (e) {{ return e.name + ': ' + e.message; }}
    }}"""


def test_passkey_request_is_cancelled_but_password_lookup_is_not():
    async def scenario():
        async with fake_rakuten_browser(FakeRakutenState()) as page:
            await page.goto(MY_RAKUTEN_URL)  # navigator.credentials は https のページでのみ使える
            passkey = await page.evaluate(credentials_get_js("{publicKey: {challenge: new Uint8Array(32)}}"))
            password = await page.evaluate(credentials_get_js("{password: true}"))
            return passkey, password

    passkey, password = asyncio.run(scenario())
    # パスキー要求は「ユーザーがキャンセルした」のと同じ NotAllowedError で即失敗する（QRダイアログは出ない）
    assert passkey == "NotAllowedError: Passkey was cancelled by automation."
    # 保存済みパスワードの照会（publicKeyなし）はブラウザ本来の処理に任せる
    assert "cancelled by automation" not in password


def test_browser_manager_injects_cancel_script_and_uses_app_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(browser_manager, "HEADLESS_MODE", True)
    monkeypatch.setattr(browser_manager, "APP_DIR", tmp_path)

    async def scenario():
        manager = await browser_manager.create_browser_manager()
        try:
            page = await manager.get_page()
            await manager.context.route("**/*", lambda route: route.fulfill(
                status=200, content_type="text/html", body="<html><body>ok</body></html>"))
            await page.goto("https://example.test/")
            return await page.evaluate(credentials_get_js("{publicKey: {challenge: new Uint8Array(32)}}"))
        finally:
            await manager.close()

    assert asyncio.run(scenario()).startswith("NotAllowedError")
    # ログインセッションは APP_DIR/user_data に保存される
    assert (tmp_path / "user_data").is_dir()


# ---------------------------------------------------------------------------
# ログイン
# ---------------------------------------------------------------------------

def test_login_skipped_when_session_is_valid(credentials):
    state = FakeRakutenState(logged_in=True)

    async def scenario():
        async with fake_rakuten_browser(state) as page:
            return await login_to_rakuten(page)

    # my Rakuten は読み込み直後に「ログイン」を仮表示するが、ログイン済みと正しく判定する
    assert asyncio.run(scenario()) is True
    assert state.login_page_hits == 0


def test_first_login_cancels_passkey_and_uses_password(credentials, log_to_tmp):
    state = FakeRakutenState(logged_in=False)

    async def scenario():
        async with fake_rakuten_browser(state) as page:
            return await login_to_rakuten(page), page.url

    ok, url = asyncio.run(scenario())
    assert ok is True
    assert url == MY_RAKUTEN_URL
    log = read_log(log_to_tmp)
    assert "ユーザーIDを入力しました" in log
    assert "パスキー認証をキャンセルし、パスワードでのログインに切り替えます" in log
    assert "パスワードを入力しました" in log
    assert "楽天市場へのログインに成功しました" in log


def test_wrong_password_is_submitted_only_once(monkeypatch, log_to_tmp):
    monkeypatch.setattr(rakuten_login, "RAKUTEN_USER_ID", "user@example.com")
    monkeypatch.setattr(rakuten_login, "RAKUTEN_PASSWORD", "wrong-password")

    async def scenario():
        async with fake_rakuten_browser(FakeRakutenState()) as page:
            await page.goto("https://login.account.rakuten.com/sso/authorize")
            ok = await complete_login_form(page, timeout=60000)
            return ok, await page.evaluate("window.__pwSubmits")

    ok, submits = asyncio.run(scenario())
    assert ok is False
    # アカウントロックを防ぐため、誤ったパスワードを再送信しない
    assert submits == 1
    assert "[ERROR] パスワードを送信しましたがログインできませんでした" in read_log(log_to_tmp)


def test_login_form_without_credentials_does_nothing(monkeypatch, log_to_tmp):
    monkeypatch.setattr(rakuten_login, "RAKUTEN_USER_ID", "")
    monkeypatch.setattr(rakuten_login, "RAKUTEN_PASSWORD", "")

    async def scenario():
        async with fake_rakuten_browser(FakeRakutenState()) as page:
            await page.goto("https://login.account.rakuten.com/sso/authorize")
            return await complete_login_form(page), await page.locator("#user_id").input_value()

    ok, typed = asyncio.run(scenario())
    assert ok is False
    assert typed == ""
    assert "[ERROR] 楽天のログイン情報が設定されていません。" in read_log(log_to_tmp)


# ---------------------------------------------------------------------------
# ROOM投稿
# ---------------------------------------------------------------------------

def post_scenario(state: FakeRakutenState, description="テストの紹介文です。", item_url=ITEM_URL, item_code=""):
    async def scenario():
        async with fake_rakuten_browser(state) as page:
            await page.goto(item_url, wait_until="domcontentloaded")
            return await post_item_to_room(page, description, item_code)
    return asyncio.run(scenario())


def test_post_new_item(credentials):
    state = FakeRakutenState(logged_in=True)
    assert post_scenario(state, "新しい紹介文") is PostResult.POSTED
    assert state.posts == ["新しい紹介文"]


def test_post_already_collected_item(credentials):
    state = FakeRakutenState(logged_in=True, collected={ITEM_CODE})
    assert post_scenario(state) is PostResult.ALREADY_COLLECTED
    # すでにコレ済みの商品は投稿しない
    assert state.posts == []


def test_post_with_reauthentication(credentials, log_to_tmp):
    # ROOM投稿ボタンを押すと /session/upgrade の再認証が入るケース
    state = FakeRakutenState(logged_in=True, require_reauth=True)
    assert post_scenario(state, "再認証後の紹介文") is PostResult.POSTED
    assert state.posts == ["再認証後の紹介文"]
    log = read_log(log_to_tmp)
    assert "ROOMへの投稿前に再認証を求められたため、ログインします" in log
    assert "再認証の確認画面で「次へ」をクリックしました" in log
    assert "パスキー認証をキャンセルし、パスワードでのログインに切り替えます" in log


def test_post_item_via_share_menu_link(credentials):
    # 「ROOMに投稿」ボタンが無く、閉じたシェアメニュー内の「ROOMに投稿する」リンクから投稿する
    state = FakeRakutenState(logged_in=True)
    assert post_scenario(state, "シェアメニューの紹介文", item_url=SHARE_MENU_ITEM_URL) is PostResult.POSTED
    assert state.posts == ["シェアメニューの紹介文"]


def test_post_share_menu_item_already_collected(credentials):
    state = FakeRakutenState(logged_in=True, collected={SHARE_MENU_ITEM_CODE})
    assert post_scenario(state, item_url=SHARE_MENU_ITEM_URL) is PostResult.ALREADY_COLLECTED
    assert state.posts == []


def test_post_share_menu_item_with_reauthentication(credentials, log_to_tmp):
    state = FakeRakutenState(logged_in=True, require_reauth=True)
    assert post_scenario(state, "再認証後の紹介文", item_url=SHARE_MENU_ITEM_URL) is PostResult.POSTED
    assert state.posts == ["再認証後の紹介文"]
    assert "ROOMへの投稿前に再認証を求められたため、ログインします" in read_log(log_to_tmp)


def test_post_falls_back_to_item_code(credentials):
    # シェアメニューにROOM投稿リンクが無くても、ItemCodeからROOMの投稿画面を開いて投稿する
    state = FakeRakutenState(logged_in=True, share_menu_room_link=False)
    result = post_scenario(state, "ItemCodeからの紹介文", item_url=SHARE_MENU_ITEM_URL, item_code=SHARE_MENU_ITEM_CODE)
    assert result is PostResult.POSTED
    assert state.posts == ["ItemCodeからの紹介文"]


def test_post_fails_without_room_link_or_item_code(credentials, log_to_tmp):
    state = FakeRakutenState(logged_in=True, share_menu_room_link=False)
    assert post_scenario(state, item_url=SHARE_MENU_ITEM_URL) is PostResult.FAILED
    assert state.posts == []
    assert "[ERROR] ROOMの投稿画面を開けませんでした" in read_log(log_to_tmp)


@pytest.mark.parametrize("item_url, item_code", [
    (KOBO_ITEM_URL, KOBO_ITEM_CODE),        # 楽天Kobo: ROOMの仕様で投稿できない
    (DELETED_ITEM_URL, DELETED_ITEM_CODE),  # 削除された商品: ROOMの /mix/items（空の画面）に転送される
])
def test_not_postable_item_is_detected(credentials, log_to_tmp, item_url, item_code):
    state = FakeRakutenState(logged_in=True)
    result = post_scenario(state, item_url=item_url, item_code=item_code)
    assert result is PostResult.NOT_POSTABLE
    assert not result.is_success
    assert state.posts == []
    log = read_log(log_to_tmp)
    # 投稿できない商品の画面であることと、そのURLをログに残す
    assert "[WARNING] ROOMに投稿できない商品です（楽天Kobo・削除された商品など）。URL: https://room.rakuten.co.jp/mix/" in log
    # 紹介文欄を探して失敗扱いにしない
    assert "紹介文欄が見つかりませんでした" not in log


def test_not_postable_item_after_reauthentication(credentials, log_to_tmp):
    # 再認証を求められた後に「投稿できない商品」の画面になる場合も、投稿できない商品として扱う
    state = FakeRakutenState(logged_in=True, require_reauth=True)
    result = post_scenario(state, item_url=KOBO_ITEM_URL, item_code=KOBO_ITEM_CODE)
    assert result is PostResult.NOT_POSTABLE
    assert state.posts == []
    log = read_log(log_to_tmp)
    assert "ROOMへの投稿前に再認証を求められたため、ログインします" in log
    assert "ROOMに投稿できない商品です" in log


@pytest.mark.parametrize("path", ["/mix/out", "/mix/items"])
def test_not_postable_detection_is_quick(path):
    # 投稿できない商品の画面は、URLだけで紹介文欄の検索（約1分）を待たずにすぐ判定する
    # （「投稿できない商品」の文言が無い画面でも判定できることを確認する）
    async def scenario():
        async with fake_rakuten_browser(FakeRakutenState(logged_in=True)) as page:
            await page.route(f"**{path}*", lambda route: route.fulfill(
                status=200, content_type="text/html; charset=utf-8", body="<p>ROOM</p>"))
            await page.goto(f"https://room.rakuten.co.jp{path}")
            start = asyncio.get_running_loop().time()
            result = await is_not_postable_page(page)
            return result, asyncio.get_running_loop().time() - start

    result, elapsed = asyncio.run(scenario())
    assert result is True
    assert elapsed < 3


@pytest.mark.parametrize("content, expected", [
    # URLが /mix/out でなくても、画面に「投稿できない商品」の文言が出ていれば判定する
    (NOT_POSTABLE_PAGE, True),
    # 通常の投稿画面は投稿できない商品と判定しない
    (COLLECT_PAGE.replace("__ALREADY__", "false"), False),
])
def test_is_not_postable_page_by_content(content, expected):
    async def scenario():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            page = await browser.new_page()
            await page.set_content(content)
            result = await is_not_postable_page(page, timeout=3000)
            await browser.close()
            return result

    assert asyncio.run(scenario()) is expected


def test_is_not_postable_page_times_out_when_nothing_appears():
    # 商品名も投稿できない商品の文言も出ない場合は、従来どおり紹介文欄の検索に進む（False）
    async def scenario():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            page = await browser.new_page()
            await page.set_content("<p>読み込み中</p>")
            result = await is_not_postable_page(page, timeout=1500)
            await browser.close()
            return result

    assert asyncio.run(scenario()) is False


def test_failure_log_includes_page_url(credentials, log_to_tmp, monkeypatch):
    # 紹介文欄が見つからない場合は、その時点の画面のURLをログに残す
    import room_posting
    monkeypatch.setattr(room_posting, "is_not_postable_page", _never_not_postable)
    state = FakeRakutenState(logged_in=True)

    async def scenario():
        async with fake_rakuten_browser(state) as page:
            await page.goto(ITEM_URL, wait_until="domcontentloaded")
            # 紹介文欄・商品名の無い画面にする
            await page.route("**/mix/collect*", lambda route: route.fulfill(
                status=200, content_type="text/html; charset=utf-8", body="<p>メンテナンス中</p>"))
            return await post_item_to_room(page, "紹介文", ITEM_CODE)

    assert asyncio.run(scenario()) is PostResult.FAILED
    assert ("[ERROR] 紹介文欄が見つかりませんでした。全セレクタが失敗しました。"
            "URL: https://room.rakuten.co.jp/mix/collect?itemcode=test-shop%3Atest-item") in read_log(log_to_tmp)


async def _never_not_postable(page, timeout=30000):
    return False


@pytest.mark.parametrize("already", [True, False])
def test_is_already_collected(already):
    async def scenario():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            page = await browser.new_page()
            await page.set_content(COLLECT_PAGE.replace("__ALREADY__", "true" if already else "false"))
            result = await is_already_collected(page, timeout=3000)
            dialog_left = await page.locator("#dialog").count()
            await browser.close()
            return result, dialog_left

    result, dialog_left = asyncio.run(scenario())
    assert result is already
    # ダイアログは「OK」で閉じる
    assert dialog_left == 0
