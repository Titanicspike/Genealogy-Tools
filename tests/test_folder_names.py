import os

from Scraping.FolderNameSerializer import FOLDER_NAME_MAX, LimitFolderName, SerializeFolderName

LONG = "第四十區酒類賣捌人匿名組合ノ組合員辭退承認" * 20


def test_short_names_are_unchanged():
    for name in ["劉氏族譜 - 劉氏 [3f2a9c1d]", "Lin Family Genealogy (film 008123456)", "黃氏招治鑛業權相續屆處分ノ件. [00001528005X002]"]:
        assert SerializeFolderName(name) == name


def test_long_name_keeps_its_end_tag(tmp_path):
    for tag in ["[00102972004]", "[1-abc-2]", "(film 008123456)"]:
        name = SerializeFolderName(f"{LONG} {tag}")
        assert len(name) == FOLDER_NAME_MAX
        assert name.startswith(LONG[:50]) and name.endswith(f"… {tag}")
        os.makedirs(tmp_path / name)  # Windows accepts it


def test_long_name_without_a_tag_is_cut(tmp_path):
    name = SerializeFolderName(LONG)  # as for a ZTZupu or MyChinaRoots title
    assert len(name) == FOLDER_NAME_MAX and name.endswith("…")
    os.makedirs(tmp_path / name)


def test_characters_outside_the_bmp_count_twice():
    name = LimitFolderName("𠀀" * 150 + " [id]")  # Windows counts each as two units
    assert len(name.encode("utf-16-le")) // 2 <= FOLDER_NAME_MAX
    assert name.endswith("… [id]")
