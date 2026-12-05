"""
テスト用の偽の楽天サイト

Playwrightの通信差し替え（route）で、楽天のログイン画面・my Rakuten・商品ページ・ROOM投稿画面を再現する。
実際の楽天には一切アクセスしない（想定外のURLはすべて遮断する）ため、
テストでROOMに投稿されたり、楽天アカウントがロックされたりすることはない。

再現している実際の画面の流れ（2026年10月に調査）:
- ログイン: ユーザーID →「次へ」→ パスキー要求（navigator.credentials.get）
  → キャンセルされると「パスキーを確認できませんでした」「パスワードを使用する」→ パスワード →「次へ」
- ROOM投稿時の再認証（/session/upgrade）:「〇〇として続けますか？」→「次へ」（div要素）→ 以降は同上
- my Rakuten: ログイン済みでも読み込み直後は「ログイン」を仮表示し、少し後に「ログアウト」に切り替わる
- ROOM投稿画面: 投稿済みの商品は読み込み後に「すでにコレ！している商品です」ダイアログが出る
- 楽天Kobo（2026年12月に調査）: 商品ページ（books.rakuten.co.jp/rk/...）のシェアメニューは
  LINE・X・Facebook・メールのみで、ROOMに投稿するリンクは無い。紙書籍（楽天ブックス）へのリンクはある
- ROOMに投稿できない商品: ROOMの投稿画面のURL（/mix?itemcode=...）を開くとサーバー側で転送される
  - 楽天Kobo: /mix/out に転送され、「楽天市場の商品の中で投稿できない商品は以下の通りです。」と表示される
  - 削除された商品: /mix/items?itemcode=... に転送され、商品の無い空の画面になる（/mix/out になる商品もある）
- 削除された商品: 商品ページが404になり、ショップのトップページに転送される
"""
import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from urllib.parse import parse_qs, quote, urlparse

from playwright.async_api import async_playwright

from browser_manager import CANCEL_PASSKEY_SCRIPT

CORRECT_PASSWORD = "correct-password"
MY_RAKUTEN_URL = "https://my.rakuten.co.jp/"
ITEM_URL = "https://item.rakuten.co.jp/test-shop/test-item/"
ITEM_CODE = "test-shop:test-item"
# 「ROOMに投稿」ボタンが無く、シェアボタンのメニュー内にROOM投稿リンクがある商品ページ
# （このような商品が実際にあるかは未確認。シェアメニューから開く処理を確認するために残している）
SHARE_MENU_ITEM_URL = "https://item.rakuten.co.jp/share-shop/share-item/"
SHARE_MENU_ITEM_CODE = "share-shop:share-item"
# 楽天Kobo（ShopID 213310）の商品ページ。ROOMの仕様で投稿できず、ROOM投稿リンクも無い
KOBO_ITEM_URL = "https://books.rakuten.co.jp/rk/test-kobo-item/"
KOBO_ITEM_CODE = "rakutenkobo-ebooks:test-kobo-item"
# 削除された商品（商品ページが404になり、ショップのトップページに転送される）
DELETED_ITEM_URL = "https://item.rakuten.co.jp/test-shop/deleted-item/"
DELETED_ITEM_CODE = "test-shop:deleted-item"
SHOP_TOP_URL = "https://www.rakuten.co.jp/test-shop/"


@dataclass
class FakeRakutenState:
    """偽の楽天サイトの状態（テストから設定・確認する）"""
    logged_in: bool = False             # my Rakutenでログイン済みとして表示するか
    require_reauth: bool = False        # ROOM投稿時に再認証（/session/upgrade）を求めるか
    collected: set = field(default_factory=set)   # すでにコレ済みの商品コード
    share_menu_room_link: bool = True   # シェアメニューの商品ページにROOM投稿リンクを置くか（Falseなら無い）
    login_page_hits: int = 0            # ログイン画面が表示された回数
    posts: list = field(default_factory=list)     # ROOMに投稿された内容


LOGIN_PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>楽天会員 ログイン</title></head>
<body><div id="app"></div><script>
const params = new URLSearchParams(location.search);
const next = params.get('next') || '__MY_URL__';
const app = document.getElementById('app');
window.__pwSubmits = 0;
function show(html) { app.innerHTML = html; }

function idScreen() {
  show('<p>楽天会員 ログイン</p><input id="user_id" name="username"><div id="cta001" role="button">次へ</div>');
  document.getElementById('cta001').onclick = () => {
    if (document.getElementById('user_id').value) passkeyScreen();
  };
}
function continueScreen() {
  show('<p>「パスキー」に進みます</p><p>user@example.comとして続けますか？</p><div id="prim_81" role="button">次へ</div>');
  document.getElementById('prim_81').onclick = passkeyScreen;
}
async function passkeyScreen() {
  show('<p>パスキーで認証しています</p>');
  try {
    await navigator.credentials.get({publicKey: {
      challenge: new Uint8Array(32), timeout: 600000,
      allowCredentials: [{type: 'public-key', id: new Uint8Array(16)}]}});
    show('<p>パスキーで認証しました</p>');
  } catch (e) {
    window.__passkeyError = e.name;
    show('<p>パスキーを確認できませんでした</p>' +
         '<div id="prim_570" role="button">もう一度パスキーを試す</div>' +
         '<div id="seco_571" role="button">パスワードを使用する</div>');
    document.getElementById('seco_571').onclick = passwordScreen;
  }
}
function passwordScreen() {
  show('<p>ようこそ user@example.com</p><input id="password_current" type="password">' +
       '<div id="cta011" role="button">次へ</div><p id="err"></p>');
  document.getElementById('cta011').onclick = () => {
    window.__pwSubmits++;
    if (document.getElementById('password_current').value === '__PASSWORD__') {
      location.href = '/complete?next=' + encodeURIComponent(next);
    } else {
      document.getElementById('err').textContent = 'ユーザIDまたはパスワードが正しくありません';
    }
  };
}
if (location.pathname.startsWith('/session/upgrade')) continueScreen(); else idScreen();
</script></body></html>"""

MY_RAKUTEN_PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>my Rakuten</title></head>
<body><header><a id="header-login" href="__LOGIN_URL__">ログイン</a></header><main id="main"></main><script>
// 実際のmy Rakutenと同様、確定するまで「ログイン」を仮表示する
setTimeout(() => {
  if (__LOGGED_IN__) {
    document.querySelector('header').innerHTML = '<a href="#">ログアウト</a>';
    document.getElementById('main').innerHTML = '<p>こんにちは テスト さん</p>';
  } else {
    document.getElementById('main').innerHTML =
      '<p>my Rakutenへようこそ</p><p>ご利用にはログインが必要です</p><a href="__LOGIN_URL__">ログイン</a>';
  }
}, 1000);
</script></body></html>"""

ITEM_PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>テスト商品</title></head>
<body><h1>テスト商品</h1>
<a aria-label="ROOMに投稿" href="https://room.rakuten.co.jp/mix?itemcode=__ITEM_CODE__" target="_self">ROOMに投稿</a>
</body></html>"""

# シェアメニューの商品ページ: シェアボタンを押すとメニューが開き、「ROOMに投稿する」が新しいタブでROOMを開く。
# 閉じたメニューは opacity:0 で隠れている（Playwrightでは「表示中」と判定されるがクリックできない）
SHARE_MENU_ITEM_PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>テスト商品（シェアメニュー）</title>
<style>
.snsShare{position:relative}
.snsShare__menu{position:absolute;top:30px;left:0;opacity:0;pointer-events:none}
.snsShare.is-open .snsShare__menu{opacity:1;pointer-events:auto}
</style></head>
<body><h1>テスト商品（シェアメニュー）</h1>
<div class="snsShare"><button class="snsShare__button" type="button">シェア</button>
<ul class="snsShare__menu"><li><a class="item__x" href="#">Xでポスト</a></li>__ROOM_LINK__</ul></div>
<script>
document.querySelector('.snsShare__button').onclick = () =>
  document.querySelector('.snsShare').classList.toggle('is-open');
</script></body></html>"""

SHARE_MENU_ROOM_LINK = ('<li><a class="item__room" data-ratid="item_share_room" target="_blank" '
                        'href="https://room.rakuten.co.jp/mix?itemcode=__ITEM_CODE__&scid=we_share">ROOMに投稿する</a></li>')

# 楽天Koboの商品ページ（実際の画面に合わせ、シェアメニューにROOM投稿リンクは無い）
KOBO_ITEM_PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>楽天Kobo電子書籍ストア: テスト電子書籍</title>
<style>
.snsShare{position:relative}
.snsShare__menu{position:absolute;top:30px;left:0;opacity:0;pointer-events:none}
.snsShare.is-open .snsShare__menu{opacity:1;pointer-events:auto}
</style></head>
<body><h1>テスト電子書籍</h1>
<div class="snsShare"><button class="snsShare__button" type="button"></button>
<ul class="snsShare__menu"><li><a href="#">LINEで送る</a></li><li><a href="#">Xにポストする</a></li>
<li><a href="#">Facebookでシェアする</a></li><li><a href="#">メールでシェアする</a></li></ul></div>
<table><tr><td>紙書籍 (コミック)</td>
<td><a href="https://books.rakuten.co.jp/rb/test-paper-book/?l-id=item-c-pbook-n">テスト電子書籍</a></td></tr></table>
<script>
document.querySelector('.snsShare__button').onclick = () =>
  document.querySelector('.snsShare').classList.toggle('is-open');
</script></body></html>"""

# ショップのトップページ（削除された商品のページから転送される）
SHOP_TOP_PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>楽天市場 | テストショップ</title></head>
<body><h1>テストショップ</h1><p>すべての商品</p></body></html>"""

# 削除された商品の投稿画面を開いたときの画面（商品の無い空のROOMの画面。「投稿できない商品」の文言は無い）
NO_ITEM_PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>ROOM - 欲しい! に出会える。</title></head>
<body><p>ROOM</p><input placeholder="さんのROOMで探す"><p>フォロー 0</p><p>フォロワー 0</p>
<button>フォロー</button></body></html>"""

# ROOMに投稿できない商品の画面（実際の画面の文言）
NOT_POSTABLE_PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>ROOM - 欲しい! に出会える。</title></head>
<body><p>ROOM</p><p>楽天市場の商品の中で投稿できない商品は以下の通りです。</p>
<ul><li>楽天Koboの商品</li><li>楽天ブックス（ダウンロード）の商品</li><li>サーチ非表示設定商品</li>
<li>楽天トラベルなど楽天市場以外のサービス</li><li>医薬品</li></ul><button>閉じる</button></body></html>"""

COLLECT_PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>ROOM</title>
<style>#dialog{position:fixed;inset:0;background:rgba(0,0,0,.5)}</style></head>
<body><p>コレ！して投稿する</p><div class="item-name">テスト商品</div>
<textarea id="collect-content" name="content"></textarea>
<button class="button button-red collect-btn">完了</button><p id="result"></p>
<script>
document.querySelector('.collect-btn').onclick = async () => {
  await fetch('/api/collect', {method: 'POST', body: document.getElementById('collect-content').value});
  document.querySelector('.collect-btn').style.display = 'none';
  document.getElementById('result').textContent = '投稿しました';
};
if (__ALREADY__) {
  // 実際のROOMと同様、読み込み後少し遅れてダイアログが出て、完了ボタンを覆う
  setTimeout(() => {
    const d = document.createElement('div');
    d.id = 'dialog';
    d.innerHTML = '<div><p>すでにコレ！している商品です</p><button id="ok">OK</button></div>';
    document.body.appendChild(d);
    document.getElementById('ok').onclick = () => d.remove();
  }, 500);
}
</script></body></html>"""

REDIRECT_PAGE = """<!doctype html><html><head><meta charset="utf-8"></head>
<body><script>location.replace(__TARGET__);</script></body></html>"""


def _html(route, body: str):
    return route.fulfill(status=200, content_type="text/html; charset=utf-8", body=body)


def _redirect(route, target: str):
    return _html(route, REDIRECT_PAGE.replace("__TARGET__", json.dumps(target)))


def _login_url(next_url: str, path: str = "/sso/authorize") -> str:
    return f"https://login.account.rakuten.com{path}?next={quote(next_url, safe='')}"


async def _handle(route, state: FakeRakutenState):
    url = urlparse(route.request.url)
    query = parse_qs(url.query)
    host, path = url.hostname, url.path

    if host == "login.account.rakuten.com":
        if path == "/complete":
            # パスワード認証に成功した（再認証の場合はROOMへ戻る）
            next_url = query.get("next", [MY_RAKUTEN_URL])[0]
            state.logged_in = True
            if "room.rakuten.co.jp" in next_url:
                state.require_reauth = False
            return await _redirect(route, next_url)
        state.login_page_hits += 1
        return await _html(route, LOGIN_PAGE.replace("__MY_URL__", MY_RAKUTEN_URL)
                           .replace("__PASSWORD__", CORRECT_PASSWORD))

    if host == "my.rakuten.co.jp":
        return await _html(route, MY_RAKUTEN_PAGE
                           .replace("__LOGGED_IN__", "true" if state.logged_in else "false")
                           .replace("__LOGIN_URL__", _login_url(MY_RAKUTEN_URL)))

    if host == "books.rakuten.co.jp" and path == urlparse(KOBO_ITEM_URL).path:
        return await _html(route, KOBO_ITEM_PAGE)

    if host == "item.rakuten.co.jp":
        if path == urlparse(DELETED_ITEM_URL).path:
            # 実際の楽天と同様、404を返してショップのトップページに転送する
            return await route.fulfill(status=404, content_type="text/html; charset=utf-8",
                                       body=REDIRECT_PAGE.replace("__TARGET__", json.dumps(SHOP_TOP_URL)))
        if path == urlparse(SHARE_MENU_ITEM_URL).path:
            room_link = SHARE_MENU_ROOM_LINK if state.share_menu_room_link else ""
            return await _html(route, SHARE_MENU_ITEM_PAGE.replace("__ROOM_LINK__", room_link)
                               .replace("__ITEM_CODE__", quote(SHARE_MENU_ITEM_CODE, safe="")))
        return await _html(route, ITEM_PAGE.replace("__ITEM_CODE__", quote(ITEM_CODE, safe="")))

    if host == "www.rakuten.co.jp" and path == urlparse(SHOP_TOP_URL).path:
        return await _html(route, SHOP_TOP_PAGE)

    if host == "room.rakuten.co.jp":
        item_code = query.get("itemcode", [""])[0]
        if path == "/mix":
            collect_url = f"https://room.rakuten.co.jp/mix/collect?itemcode={quote(item_code, safe='')}"
            if state.require_reauth:
                # 再認証が終わると、開こうとしたROOMのURL（/mix?itemcode=...）に戻る
                return await _redirect(route, _login_url(route.request.url, path="/session/upgrade"))
            # 投稿できない商品は転送する（実際のROOMはHTTP 302で転送するが、route.fulfill の302の転送先は
            # route を通らず本物の楽天につながってしまうため、他の転送と同じくJavaScriptで転送する）
            if item_code == KOBO_ITEM_CODE:
                return await _redirect(route, "https://room.rakuten.co.jp/mix/out")
            if item_code == DELETED_ITEM_CODE:
                return await _redirect(route, f"https://room.rakuten.co.jp/mix/items?itemcode={item_code}")
            return await _redirect(route, collect_url)
        if path == "/mix/out":
            return await _html(route, NOT_POSTABLE_PAGE)
        if path == "/mix/items":
            return await _html(route, NO_ITEM_PAGE)
        if path == "/mix/collect":
            return await _html(route, COLLECT_PAGE.replace(
                "__ALREADY__", "true" if item_code in state.collected else "false"))
        if path == "/api/collect":
            state.posts.append(route.request.post_data)
            return await route.fulfill(status=200, body="ok")

    # 想定外のURL（実際のインターネット）への通信はすべて遮断する
    return await route.abort()


@asynccontextmanager
async def fake_rakuten_browser(state: FakeRakutenState):
    """
    偽の楽天サイトにつながったブラウザのページを返す。
    本番の BrowserManager と同様に、パスキーをキャンセルするスクリプトを注入する。
    """
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        context = await browser.new_context()
        await context.add_init_script(CANCEL_PASSKEY_SCRIPT)
        async def handler(route):
            await _handle(route, state)

        await context.route("**/*", handler)
        # 本物のサーバーから届いた応答を記録する（偽ページの応答は接続先のアドレスが None になる）
        server_addrs = []
        context.on("response", lambda response: server_addrs.append(
            (response.url, asyncio.ensure_future(response.server_addr()))))
        page = await context.new_page()
        page.set_default_timeout(30000)
        try:
            yield page
        finally:
            real_urls = [url for url, addr in server_addrs if await addr is not None]
            await browser.close()
            # テストが実際のインターネット（本物の楽天など）につながっていないことを確認する
            assert not real_urls, f"テストが本物のサーバーにアクセスしました: {real_urls}"
