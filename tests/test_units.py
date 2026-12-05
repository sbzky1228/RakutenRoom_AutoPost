"""ブラウザを使わない単体テスト（設定・スプレッドシート・ChatGPT・ログ・main）"""
from pathlib import Path
from types import SimpleNamespace

import pytest

import chatgpt_manager
import config
import line_notifier
import logger as logger_module
from google_sheets_manager import GoogleSheetsManager
from rakuten_login import is_login_page
from room_posting import PostResult, is_room_or_login_page

PROJECT_DIR = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------

def test_app_dir_is_project_dir_when_not_frozen():
    # python main.py で実行したときは、user_data・logs をプロジェクト直下に作る
    assert config.APP_DIR == PROJECT_DIR


def test_resolve_path_from_env(tmp_path):
    (tmp_path / "service_account.json").write_text("{}")
    assert config._resolve_path_from_env("", tmp_path) == ""
    # 相対パスは .env のあるフォルダを基準に解決する
    assert config._resolve_path_from_env("service_account.json", tmp_path) == str(tmp_path / "service_account.json")
    absolute = str(tmp_path / "other.json")
    assert config._resolve_path_from_env(absolute, PROJECT_DIR) == absolute


# ---------------------------------------------------------------------------
# URL判定・投稿結果
# ---------------------------------------------------------------------------

def test_is_login_page():
    assert is_login_page("https://login.account.rakuten.com/sso/authorize?client_id=x")
    assert is_login_page("https://login.account.rakuten.com/session/upgrade?token=x#/sign_in/webauthn")
    assert not is_login_page("https://my.rakuten.co.jp/")


def test_is_room_or_login_page():
    assert is_room_or_login_page("https://room.rakuten.co.jp/mix/collect?itemcode=1")
    assert is_room_or_login_page("https://login.account.rakuten.com/session/upgrade")
    assert not is_room_or_login_page("https://item.rakuten.co.jp/shop/item/")


def test_post_result_is_success():
    # 新規投稿・すでにコレ済みはシートを「済」、投稿できない商品は「対象外」、失敗は「不可」にする
    assert PostResult.POSTED.is_success
    assert PostResult.ALREADY_COLLECTED.is_success
    assert not PostResult.NOT_POSTABLE.is_success
    assert not PostResult.FAILED.is_success


# ---------------------------------------------------------------------------
# スプレッドシート（Google Sheets API は偽物に置き換える）
# ---------------------------------------------------------------------------

HEADER = ['ItemURL', 'ShopCode', 'ItemID', 'ItemCode', 'ItemName', 'CollectionName',
          'CollectionGenre', 'PostStatus', 'PostedDate', 'CollectionStatus', 'CollectedDate']


def row(url, status, date=''):
    return [url, 'shop', 'id', 'shop:id', '商品名', '', '', status, date, '未', '']


class FakeSheetsService:
    """GoogleSheetsManager が使う service.spreadsheets().values().get/update(...).execute() の偽物"""

    def __init__(self, values):
        self.values_data = values
        self.updates = []

    def spreadsheets(self):
        return self

    def values(self):
        return self

    def get(self, spreadsheetId, range):
        return SimpleNamespace(execute=lambda: {'values': self.values_data})

    def update(self, spreadsheetId, range, valueInputOption, body):
        self.updates.append((range, body['values']))
        return SimpleNamespace(execute=lambda: {})


def test_connect_counts_existing_item_codes(monkeypatch):
    # 既存の商品コード（D列）をヘッダー行を除いて取得する（同じ商品コードの重複行は1件と数える）
    import google_sheets_utils

    service = FakeSheetsService([HEADER, row('u1', '済'), row('u2', '未'), ['u3', 'shop', 'id', 'shop:other', '商品名'],
                                 ['u4', 'shop']])
    requested = []
    original_get = service.get

    def get(spreadsheetId, range):
        requested.append(range)
        return original_get(spreadsheetId, range)

    monkeypatch.setattr(service, 'get', get)
    monkeypatch.setattr(google_sheets_utils.service_account.Credentials, 'from_service_account_file',
                        lambda path, scopes: 'creds')
    monkeypatch.setattr(google_sheets_utils, 'build', lambda *args, **kwargs: service)

    result_service, codes = google_sheets_utils.connect_to_sheets_and_get_existing_codes()
    assert result_service is service
    assert codes == {'shop:id', 'shop:other'}
    assert requested == [f"{config.SHEET_NAME}!A:D"]


def test_get_unposted_items_returns_only_mi():
    service = FakeSheetsService([HEADER, row('u1', '済'), row('u2', '未'), row('u3', '不可'), row('u4', '未')])
    items = GoogleSheetsManager(service).get_unposted_items()
    assert [item['ItemURL'] for item in items] == ['u2', 'u4']


def test_get_unposted_items_missing_column():
    service = FakeSheetsService([HEADER[:-1], row('u1', '未')])
    assert GoogleSheetsManager(service).get_unposted_items() == []


def test_update_status_prefers_mi_row_when_url_is_duplicated():
    # 同じURLが2行ある場合、投稿対象として取得された「未」の行（3行目）を更新する
    service = FakeSheetsService([HEADER, row('dup', '不可', '2026-09-28'), row('dup', '未')])
    assert GoogleSheetsManager(service).update_post_status_by_url('dup', '済', '2026-10-12')
    assert service.updates == [(f"{config.SHEET_NAME}!H3:I3", [['済', '2026-10-12']])]


def test_update_status_falls_back_to_first_match():
    service = FakeSheetsService([HEADER, row('u1', '済'), row('u1', '不可')])
    assert GoogleSheetsManager(service).update_post_status_by_url('u1', '未', '')
    assert service.updates[0][0].endswith('H2:I2')


def test_update_status_url_not_found():
    service = FakeSheetsService([HEADER, row('u1', '未')])
    assert not GoogleSheetsManager(service).update_post_status_by_url('unknown', '済', '2026-10-12')
    assert service.updates == []


# ---------------------------------------------------------------------------
# ChatGPT（OpenAI API は偽物に置き換える）
# ---------------------------------------------------------------------------

def fake_openai(monkeypatch, content='紹介文です。', error=None):
    calls = []

    class FakeCompletions:
        def create(self, **kwargs):
            calls.append(kwargs)
            if error:
                raise error
            choice = SimpleNamespace(message=SimpleNamespace(content=content), finish_reason='stop')
            return SimpleNamespace(choices=[choice])

    class FakeOpenAI:
        def __init__(self, api_key):
            self.chat = SimpleNamespace(completions=FakeCompletions())

    monkeypatch.setattr(chatgpt_manager, 'OpenAI', FakeOpenAI)
    return calls


def test_gpt6_uses_max_completion_tokens_and_low_reasoning(monkeypatch):
    calls = fake_openai(monkeypatch)
    monkeypatch.setattr(chatgpt_manager, 'OPENAI_MODEL', 'gpt-6.1-sol')
    assert chatgpt_manager.generate_description('テスト商品') == '紹介文です。'
    params = calls[0]
    assert params['model'] == 'gpt-6.1-sol'
    # GPT-5/6系は max_tokens・temperature 非対応。reasoning_effort は none 非対応モデルがあるため low
    assert params['max_completion_tokens'] == 2000
    assert params['reasoning_effort'] == 'low'
    assert 'max_tokens' not in params and 'temperature' not in params


def test_gpt4_uses_temperature(monkeypatch):
    calls = fake_openai(monkeypatch)
    monkeypatch.setattr(chatgpt_manager, 'OPENAI_MODEL', 'gpt-4.1-mini')
    chatgpt_manager.generate_description('テスト商品')
    assert calls[0]['temperature'] == 0.7
    assert 'reasoning_effort' not in calls[0]


def test_description_strips_trailing_spaces(monkeypatch):
    # GPT-5.6系は行末にMarkdown改行用の半角スペース2つを付けて返すことがある
    fake_openai(monkeypatch, content='1行目。  \n2行目。  \n#楽天ROOM  ')
    assert chatgpt_manager.generate_description('テスト商品') == '1行目。\n2行目。\n#楽天ROOM'


def test_description_empty_or_error_returns_empty(monkeypatch):
    fake_openai(monkeypatch, content=None)
    assert chatgpt_manager.generate_description('テスト商品') == ''
    fake_openai(monkeypatch, error=RuntimeError('insufficient_quota'))
    assert chatgpt_manager.generate_description('テスト商品') == ''


# ---------------------------------------------------------------------------
# LINE通知（LINE Messaging API は偽物に置き換える）
# ---------------------------------------------------------------------------

def fake_line(monkeypatch, token='test-token', user_id='U0123', error=None):
    requests = []

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(request, timeout):
        requests.append(request)
        if error:
            raise error
        return FakeResponse()

    monkeypatch.setattr(line_notifier, 'LINE_CHANNEL_ACCESS_TOKEN', token)
    monkeypatch.setattr(line_notifier, 'LINE_USER_ID', user_id)
    monkeypatch.setattr(line_notifier.urllib.request, 'urlopen', fake_urlopen)
    return requests


def test_line_message_is_pushed_to_user(monkeypatch):
    import json
    requests = fake_line(monkeypatch)
    assert line_notifier.send_line_message('結果: 新規投稿\n商品: テスト商品')
    request = requests[0]
    assert request.full_url == 'https://api.line.me/v2/bot/message/push'
    assert request.get_header('Authorization') == 'Bearer test-token'
    body = json.loads(request.data.decode('utf-8'))
    assert body['to'] == 'U0123'
    assert body['messages'] == [{'type': 'text', 'text': '【楽天ROOM自動投稿】\n結果: 新規投稿\n商品: テスト商品'}]


def test_line_not_sent_without_settings(monkeypatch):
    requests = fake_line(monkeypatch, token='')
    assert not line_notifier.send_line_message('結果: 新規投稿')
    requests += fake_line(monkeypatch, user_id='')
    assert not line_notifier.send_line_message('結果: 新規投稿')
    assert requests == []


def test_line_error_is_logged_not_raised(monkeypatch, log_to_tmp):
    import io
    import urllib.error
    error = urllib.error.HTTPError(
        line_notifier.LINE_PUSH_URL, 401, 'Unauthorized', {}, io.BytesIO(b'{"message":"Authentication failed"}'))
    fake_line(monkeypatch, error=error)
    # 通知に失敗しても例外は出さず、投稿処理を止めない
    assert not line_notifier.send_line_message('結果: 新規投稿')
    text = Path(log_to_tmp.log_file).read_text(encoding='utf-8')
    assert '[ERROR] LINEへの通知に失敗しました（HTTP 401）: {"message":"Authentication failed"}' in text


def test_line_message_is_truncated_to_limit(monkeypatch):
    import json
    requests = fake_line(monkeypatch)
    line_notifier.send_line_message('あ' * 6000)
    body = json.loads(requests[0].data.decode('utf-8'))
    assert len(body['messages'][0]['text']) == line_notifier.MAX_TEXT_LENGTH


# ---------------------------------------------------------------------------
# ログ
# ---------------------------------------------------------------------------

def test_get_logger_returns_shared_logger(log_to_tmp):
    assert logger_module.get_logger() is log_to_tmp
    logger_module.get_logger().error('テストのエラー')
    text = Path(log_to_tmp.log_file).read_text(encoding='utf-8')
    assert '[ERROR] テストのエラー' in text


def test_default_log_dir_is_app_dir():
    # 作業フォルダ（タスクスケジューラの「開始」設定）に左右されず、APP_DIR/logs に出力する
    default = logger_module.Logger.__init__.__defaults__[0]
    assert Path(default) == config.APP_DIR / 'logs'


# ---------------------------------------------------------------------------
# main（ブラウザ・スプレッドシート・ChatGPT・LINEはすべて偽物に置き換える）
# ---------------------------------------------------------------------------

def run_main_with_fakes(monkeypatch, post_result=PostResult.POSTED, goto_status=200):
    """main() をブラウザ・スプレッドシート・ChatGPT・LINEの偽物で実行し、(シートの更新, LINE通知, 呼び出し記録) を返す"""
    import asyncio
    import main

    service = FakeSheetsService([HEADER, row('https://item.rakuten.co.jp/shop/id/', '未')])
    notices = []
    calls = []

    async def fake_goto(*args, **kwargs):
        return SimpleNamespace(status=goto_status)

    async def fake_noop(*args, **kwargs):
        return None

    fake_page = SimpleNamespace(goto=fake_goto, wait_for_load_state=fake_noop)

    async def fake_create_browser_manager():
        async def get_page():
            return fake_page
        return SimpleNamespace(get_page=get_page, close=fake_noop)

    async def fake_login(page):
        return True

    def fake_generate(name):
        calls.append('generate_description')
        return '紹介文'

    async def fake_post(page, description, item_code):
        calls.append('post_item_to_room')
        assert description == '紹介文'
        assert item_code == 'shop:id'
        return post_result

    monkeypatch.setattr(main, 'connect_to_sheets_and_get_existing_codes', lambda: (service, set()))
    monkeypatch.setattr(main, 'create_browser_manager', fake_create_browser_manager)
    monkeypatch.setattr(main, 'login_to_rakuten', fake_login)
    monkeypatch.setattr(main, 'generate_description', fake_generate)
    monkeypatch.setattr(main, 'post_item_to_room', fake_post)
    monkeypatch.setattr(main, 'send_line_message', notices.append)

    asyncio.run(main.main())
    return service.updates, notices, calls


@pytest.mark.parametrize("result, status, log_text", [
    (PostResult.POSTED, '済', '【新規投稿】'),
    (PostResult.ALREADY_COLLECTED, '済', '【すでにコレ済み】'),
    (PostResult.NOT_POSTABLE, '対象外', '[WARNING] 【対象外】ROOMに投稿できない商品のため、投稿対象から外します: 商品名'),
    (PostResult.FAILED, '不可', '[WARNING] 【失敗】投稿に失敗しました: 商品名'),
])
def test_main_updates_sheet_by_post_result(monkeypatch, log_to_tmp, result, status, log_text):
    updates, notices, calls = run_main_with_fakes(monkeypatch, post_result=result)

    assert updates == [(f"{config.SHEET_NAME}!H2:I2", [[status, updates[0][1][0][1]]])]
    assert calls == ['generate_description', 'post_item_to_room']
    assert log_text in Path(log_to_tmp.log_file).read_text(encoding='utf-8')
    # LINEにも結果を通知する
    assert len(notices) == 1 and notices[0].startswith(f"結果: {result.value}")


def test_main_skips_deleted_item_page(monkeypatch, log_to_tmp):
    # 削除された商品（商品ページが404）は、ROOMを開かず・紹介文も作らずに「対象外」にする。
    # 転送先のショップのページから別の商品を投稿してしまわないため
    updates, notices, calls = run_main_with_fakes(monkeypatch, goto_status=404)

    assert [u[1][0][0] for u in updates] == ['対象外']
    assert calls == []
    assert ("[WARNING] 【対象外】商品ページが見つからない（削除された商品）ため、投稿対象から外します: 商品名"
            in Path(log_to_tmp.log_file).read_text(encoding='utf-8'))
    assert len(notices) == 1
    assert notices[0].startswith("結果: 投稿できない商品（商品ページが削除されています）")
