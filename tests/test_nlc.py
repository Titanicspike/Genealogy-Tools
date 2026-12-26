import io
import os
import types

import pymupdf
import pytest
import requests
from PIL import Image

from Scraping import nlc

ROW = ('<li><a class="aa">{label}</a><a class="a1" href="/OutOpenBook/OpenObjectBook?aid=512&bid={bid}.0">在线阅读</a>'
       '<a onclick="catalog(\'{bid}.0\')">目录</a></li>')
DETAIL = """<input type="hidden" id="title" name="title" value="管溪徐氏宗谱">
<!-- <label>责任者：<span class="t1">old</span></label> -->
<span class="tt">责任者：</span><span class="t1">(清)徐一飞</span>
<label>出版时间：<span class="t1">清乾隆9年(1744)</span></label> <label>版印附注：<span class="t1"></span></label>
<!-- <a href="/OutOpenBook/OpenObjectBook?aid=512&bid=999.0"></a> -->
<a href="/OutOpenBook/OpenObjectBook?aid=512&bid=413.0"><input value="在线阅读" /></a>
""" + ROW.format(label="第1册", bid=413) + ROW.format(label="第2册", bid=414)


@pytest.mark.parametrize("url, expected", [
    ("http://read.nlc.cn/allSearch/searchDetail?searchType=28&showType=1&indexName=data_512&fid=0270",
     {"index": "data_512", "fid": "0270"}),
    ("https://read.nlc.cn/OutOpenBook/OpenObjectBook?aid=403&bid=76902.0", {"aid": "403", "bid": "76902.0"}),
    ("http://read.nlc.cn/OutOpenBook/OpenTwoObjectBook?aid=403&bid=76902.0&cid=143641", {"aid": "403", "bid": "76902.0"}),
])
def test_parse_link(url, expected):
    assert nlc.parse_link(url) == expected


def test_parse_link_rejects_search_pages():
    with pytest.raises(ValueError, match="detail page"):
        nlc.parse_link("http://read.nlc.cn/allSearch/searchList?searchType=28&searchWord=x")


def test_parse_book():
    book = nlc.parse_book(DETAIL)
    assert book["title"] == "管溪徐氏宗谱"
    assert book["facts"] == {"责任者": "(清)徐一飞", "出版时间": "清乾隆9年(1744)"}
    assert [(v["bid"], v["label"]) for v in book["volumes"]] == [("413.0", "第1册"), ("414.0", "第2册")]


def get(url):
    return b"var identifier = '0270';" if "OpenObjectBook" in url else DETAIL.encode()


def test_volume_link_gets_only_that_volume():
    one = nlc.find_book({"aid": "512", "bid": "414"}, get)
    whole = nlc.find_book({"index": "data_512", "fid": "0270"}, get)
    assert [v["label"] for v in one["volumes"]] == ["第2册"]
    assert len(whole["volumes"]) == 2
    assert nlc.folder_name(one) == "管溪徐氏宗谱 第2册 [512-0270-414]"
    assert nlc.folder_name(whole) == "管溪徐氏宗谱 [512-0270]"


def test_pictures_stay_on_the_library_site():
    item = "<a onclick=\"openThis(this.id,'{}','data16/L/','{}.jpg')\">"
    page = item.format("http://read.nlc.cn/doc1/", 2) + item.format("http://read.nlc.cn/doc1/", 1)
    assert nlc.parse_pictures(page) == [f"http://read.nlc.cn/doc1/data16/L/{n}.jpg" for n in (2, 1)]
    with pytest.raises(nlc.NLCError):
        nlc.parse_pictures(item.format("http://example.com/", 1))


def write_pdf(path, pages, size=(1200, 1800)):
    """A PDF of scans drawn at a third of their resolution."""
    scan = io.BytesIO()
    Image.new("RGB", size, "white").save(scan, "JPEG")
    with pymupdf.open() as document:
        for _ in range(pages):
            page = document.new_page(width=size[0] / 3, height=size[1] / 3)
            page.insert_image(page.rect, stream=scan.getvalue())
        document.save(path)


def test_download_book_resumes_after_a_failed_volume(tmp_path, monkeypatch):
    monkeypatch.setattr(nlc.time, "sleep", lambda seconds: None)
    book = nlc.find_book({"index": "data_512", "fid": "0270"}, get)
    asked, broken = [], True

    def download(browser, proxy, url, path):
        asked.append(url[-5:])
        if broken and "414" in url:
            raise RuntimeError("the library sent an empty file")
        write_pdf(path, 2 if "413" in url else 3)

    monkeypatch.setattr(nlc, "download_pdf", download)
    with pytest.raises(RuntimeError, match="empty file"):
        nlc.download_book(None, None, book, str(tmp_path))
    assert asked == ["413.0", "414.0", "414.0", "414.0"]

    asked, broken = [], False
    saved, totals = [], []
    directory = nlc.download_book(None, None, book, str(tmp_path), saved.append, totals.append)
    assert asked == ["414.0"]
    assert totals == [5]
    assert [os.path.basename(p) for p in saved] == [
        "001_0001.jpg", "001_0002.jpg", "002_0001.jpg", "002_0002.jpg", "002_0003.jpg"]
    assert sorted(os.listdir(directory)) == [os.path.basename(p) for p in saved] + ["volumes.json"]
    with Image.open(saved[0]) as image:
        assert image.size == (1200, 1800)  # the scan's own resolution


@pytest.mark.parametrize("length, body, error", [
    ("9", b"%PDF-1.7\n", None), ("0", b"", "empty"), ("99", b"%PDF-1.7\n", "stopped at 9 of 99"),
])
def test_proxy_only_accepts_whole_files(tmp_path, length, body, error):
    stream = io.BytesIO(body)
    response = types.SimpleNamespace(status=200, read=stream.read, getheader=lambda name: length)
    path = tmp_path / "volume.pdf"
    if error:
        with pytest.raises(RuntimeError, match=error):
            nlc.ReaderProxy.save(response, str(path))
    else:
        nlc.ReaderProxy.save(response, str(path))
        assert path.read_bytes() == body


def test_proxy_reaches_nowhere_else():
    with nlc.ReaderProxy() as proxy:
        answer = requests.get("http://example.com/", proxies={"http": proxy.url}, timeout=10)
    assert answer.status_code == 502


def test_reader_refusal_is_reported():
    class Page:
        def on(self, event, handler):
            self.handler = handler

        def goto(self, url, **options):
            self.handler(types.SimpleNamespace(message="仅支持局域网阅读！", dismiss=lambda: None))

    with pytest.raises(nlc.NLCError, match="仅支持局域网阅读"):
        nlc.open_reader(Page(), "http://read.nlc.cn/", lambda: True)
