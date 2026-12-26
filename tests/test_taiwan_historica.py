import json
import os
import zipfile

import pytest

from Scraping import taiwan_historica as th
from Scraping.FolderNameSerializer import FOLDER_NAME_MAX

RECORD = """<div class='data_record tr_like'>
  <div class='result_link'><span class='acc_link'><span class='meta_level_mark' lv='2'>件</span>
    <a  target=_self    >
      有關戶警機關辦理戶口查記權責各緣由報請察核案
    </a></span></div>
  <div class='result_field ' ><span class='field_name'> &#187; 典藏號</span><span class='field_value'>{id}</span></div>
  <span class='field_value'>{access}</span>
</div>"""
ONLINE = ("<span class='option  online' data-code='x' apply='0'  acckey='fabb89c033f2e83124a5313221856dc4'   >"
          "<a target='_new'>線上閱覽</a></span> / <span class='option  apply' acckey='0f581e10f43db7945b9345575f23252a'>")
ON_SITE = "<span class='option  apply' acckey='590221558a1a437cee90e8300a294bf7'>原件／國史館臺灣文獻館</span>"

VIEWER = """<table class='meta_table' id='metadata_table'>
  <tr class='meta_record' ><td class='meta_field' > </td><td class='meta_value' > </td></tr>
  <tr class='meta_record'><td class='meta_field'> 卷名：</td>
    <td class='meta_value' >縣市戶政機關與警察機關聯合辦公辦法（0038/073.7/12/2）</td></tr>
  <tr class='meta_record'><td class='meta_field'> 件名：</td><td class='meta_value' >有關戶警機關辦理戶口查記權責各緣由報請察核案</td></tr>
  <tr class='meta_record'><td class='meta_field'> 系列階層：</td><td class='meta_value' ></td></tr>
  <tr class='meta_record'><td class='meta_field'> 日期（迄）：</td><td class='meta_value' >0000-00-00</td></tr>
  <tr class='meta_record'><td class='meta_field'> 起始數位檔案碼：</td><td class='meta_value' >00407010003001.jpg</td></tr>
</table>
<div class='refer_content' id='meta_reference'  >「有關戶警機關辦理戶口查記權責各緣由報請察核案」（1949-01-21），典藏號：0040737007010003。</div>"""

BUILT = {
    "page_list": {"目錄. 01": "39J", "頁面. 0054": "e1o", "頁面. 0055": "40ed"},
    "page_thumb": {"目錄. 01": "004-07010/00407010000001.jpg", "頁面. 0054": "004-07010/00407010003001.jpg",
                   "頁面. 0055": "004-07010/00407010003002.jpg"},
    "page_access_lock": 0,
}


@pytest.mark.parametrize("url", [
    "onlinearchives.th.gov.tw/0040737007010003",
    "https://onlinearchives.th.gov.tw/index.php?id=0040737007010003",
    "https://onlinearchives.th.gov.tw/index.php?act=Archive/search/1-20/"
    + th.encode_query({"search": [{"field": "_all", "value": "0040737007010003"}], "domconf": {}}),
])
def test_parse_link(url):
    assert th.parse_link(url) == "0040737007010003"


@pytest.mark.parametrize("id", ["00001528005X002", "00005866012x0001", "00002556b01"])
@pytest.mark.parametrize("link", [
    "https://onlinearchives.th.gov.tw/{}",
    "https://onlinearchives.th.gov.tw/index.php?act=Archive/search/1-20/{}",
])
def test_parse_link_keeps_lettered_item_suffix(id, link):
    """The letter's case is kept: the site finds 00005866012x0001 but not ...X0001."""
    if "search" in link:
        id_part = th.encode_query({"search": [{"field": "_all", "value": id}]})
    else:
        id_part = id
    assert th.parse_link(link.format(id_part)) == id


@pytest.mark.parametrize("url, error", [
    ("https://onlinearchives.th.gov.tw/index.php?act=Display/image/5379517xh4_eDM", "Viewer links"),
    ("https://onlinearchives.th.gov.tw/index.php?act=Archive/search/1-20/"
     + th.encode_query({"search": [{"field": "_all", "value": "族譜"}]}), "one 典藏號"),
    ("https://onlinearchives.th.gov.tw/index.php?act=Archive", "Put the record's 典藏號"),
    ("https://example.com/0040737007010003", "Not an"),
])
def test_parse_link_rejects(url, error):
    with pytest.raises(ValueError, match=error):
        th.parse_link(url)


def test_query_round_trip_uses_the_sites_alphabet():
    query = {"search": [{"value": "臺灣?>>"}]}
    encoded = th.encode_query(query)
    assert "/" not in encoded
    assert th.decode_query(encoded) == query


def test_parse_results():
    page = "<div>" + RECORD.format(id="0040737007010003", access=ONLINE) + RECORD.format(id="0040737007010004", access=ON_SITE)
    assert th.parse_results(page) == [
        {"id": "0040737007010003", "title": "有關戶警機關辦理戶口查記權責各緣由報請察核案",
         "acckey": "fabb89c033f2e83124a5313221856dc4"},
        {"id": "0040737007010004", "title": "有關戶警機關辦理戶口查記權責各緣由報請察核案", "acckey": None},
    ]


def test_details():
    item = {"id": "0040737007010003", **th.parse_details(VIEWER)}
    assert item["facts"]["卷名"] == "縣市戶政機關與警察機關聯合辦公辦法（0038/073.7/12/2）"
    assert "系列階層" not in item["facts"]
    text = th.describe(item).splitlines()
    assert text[:2] == ["卷名：縣市戶政機關與警察機關聯合辦公辦法（0038/073.7/12/2）",
                        "件名：有關戶警機關辦理戶口查記權責各緣由報請察核案"]
    assert text[2].startswith("引用資訊：「有關戶警機關")
    assert text[3].startswith("出處：國史館臺灣文獻館") and "0040737007010003" in text[3]


class FakeSession:
    """Answers like the site, for one record."""
    opened = 0
    downloads = 0
    fail_downloads = 0
    access = ONLINE
    built = BUILT

    def __init__(self, proxy=None):
        type(self).opened += 1

    def get(self, act, **kwargs):
        if act.startswith("Archive/search/"):
            return type("R", (), {"text": RECORD.format(id="0040737007010003", access=self.access)})
        return type("R", (), {"text": VIEWER})

    def post(self, act, timeout=None):
        if act.startswith("Display/initial/"):
            return {"resouse": f"res{self.opened}", "display": "image"}
        if act.startswith("Display/built/"):
            return self.built
        raise AssertionError(act)

    open_item = th.Session.open_item
    built_all_pages = th.Session.built_all_pages

    def download_package(self, resource, path):
        type(self).downloads += 1
        assert resource == f"res{self.opened}"
        if type(self).fail_downloads:
            type(self).fail_downloads -= 1
            raise ConnectionError("dropped")
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("頁面/00407010003002.jpg", b"page 2")
            z.writestr("目錄/00407010000001.jpg", b"contents")
            z.writestr("頁面/00407010003001.jpg", b"page 1")
            z.writestr("004-070100040737007010003.pdf", b"%PDF")


@pytest.fixture
def site(monkeypatch):
    class Site(FakeSession):
        pass
    monkeypatch.setattr(th, "Session", Site)
    monkeypatch.setattr(th, "RETRY_WAITS_S", (0, 0))
    return Site


def test_download_saves_pages_in_viewer_order_and_resumes(tmp_path, site):
    saved, totals, details = [], [], []
    directory = th.download_item("0040737007010003", str(tmp_path), saved.append, totals.append, details.append)
    assert os.path.basename(directory) == "有關戶警機關辦理戶口查記權責各緣由報請察核案 [0040737007010003]"
    assert totals == [3]
    assert [open(path, "rb").read() for path in saved] == [b"contents", b"page 1", b"page 2"]
    assert details[0].startswith("卷名：")
    assert sorted(os.listdir(directory)) == ["0001.jpg", "0002.jpg", "0003.jpg", "pages.json"]

    saved.clear()
    th.download_item("0040737007010003", str(tmp_path), saved.append)
    assert len(saved) == 3 and site.downloads == 1


def test_failed_download_starts_a_new_session(tmp_path, site):
    site.fail_downloads = 1
    saved = []
    th.download_item("0040737007010003", str(tmp_path), saved.append)
    assert (site.opened, site.downloads, len(saved)) == (2, 2, 3)


@pytest.mark.parametrize("change, error", [
    (dict(access=ON_SITE), "only at the archive"),
    (dict(built={**BUILT, "page_access_lock": 1}), "click check"),
    (dict(built={"page_list": {}, "page_thumb": {}}), "no pages"),
])
def test_refusals_are_reported_without_retrying(tmp_path, site, change, error):
    for key, value in change.items():
        setattr(site, key, value)
    with pytest.raises(th.TaiwanHistoricaError, match=error):
        th.download_item("0040737007010003", str(tmp_path))
    assert site.opened == 1


def test_zip_missing_a_page_fails(tmp_path):
    path = tmp_path / "pages.zip"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("頁面/a.jpg", b"a")
    with pytest.raises(RuntimeError, match="missing 1 pages"):
        th.extract_pages(str(path), ["a.jpg", "b.jpg"], lambda n: str(tmp_path / f"{n}.jpg"), print)


def test_record_too_large_to_pack_downloads_page_by_page(tmp_path, site):
    """暫不提供全卷下載: pages come one at a time, in the viewer's order, resuming."""
    asked = []

    def refuse(self, resource, path):
        raise th.TaiwanHistoricaError("The archive refused: WARNING:暫不提供全卷下載")

    def page(self, resource, code, path):
        asked.append(code)
        if code == "e1o" and asked.count(code) == 1:
            raise ConnectionError("dropped")
        with open(path, "wb") as f:
            f.write(code.encode())

    site.download_package, site.download_page = refuse, page
    saved = []
    directory = th.download_item("0040737007010003", str(tmp_path), saved.append)
    assert [open(path, "rb").read() for path in saved] == [b"39J", b"e1o", b"40ed"]
    assert asked == ["39J", "e1o", "e1o", "40ed"]
    assert "pages.json" in os.listdir(directory)


def test_page_list_past_100_is_put_together_from_the_viewers_windows():
    """The viewer lists ~100 pages plus jumps (0200, 0250); opening the page before a jump lists the next ones."""
    def window(first, last):
        numbers = [*range(first, last + 1), *(n for n in (200, 250) if n > last)]
        labels = {f"頁面. {n:04d}": f"c{n}" for n in numbers}
        return {"page_list": {"目錄. 01": "toc", **labels},
                "page_thumb": {label: f"x/{code}.jpg" for label, code in {"目錄. 01": "toc", **labels}.items()}}

    class Viewer(th.Session):
        def __init__(self):
            self.asked = []

        def post(self, act, timeout=None):
            self.asked.append(act)
            code = act.rsplit("/", 1)[-1]
            return {"": window(1, 100), "c100": window(100, 199), "c200": window(200, 250)}[code]

    viewer = Viewer()
    built = viewer.built_all_pages("res")
    assert viewer.asked == ["Display/built/res/", "Display/built/res/c100", "Display/built/res/c200"]
    assert list(built["page_list"].values()) == ["toc", *(f"c{n}" for n in range(1, 251))]
    assert th.page_files(built)[:2] == ["toc.jpg", "c1.jpg"]


def test_item_numbers_keep_their_last_part():
    """006-090027-007 is item 007 of volume 006-090027, not the volume."""
    assert th.parse_link("https://onlinearchives.th.gov.tw/006-090027-007") == "006-090027-007"
    assert th.parse_link("onlinearchives.th.gov.tw/0040737007010003") == "0040737007010003"


def test_long_title_is_cut_short_keeping_the_id(tmp_path):
    title = "第四十區酒類賣捌人匿名組合ノ組合員辭退承認" * 20
    name = th.folder_name({"id": "00102972004", "title": title})
    assert len(name) <= FOLDER_NAME_MAX
    assert name.startswith(title[:50]) and name.endswith("… [00102972004]")
    os.makedirs(tmp_path / name)  # Windows accepts it


def test_short_folder_names_are_unchanged():
    assert th.folder_name({"id": "00001528005X002", "title": "黃氏招治鑛業權相續屆處分ノ件."}) == \
        "黃氏招治鑛業權相續屆處分ノ件. [00001528005X002]"
