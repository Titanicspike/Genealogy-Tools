import subprocess
import sys

import pytest

import reindex_all as A
import reindex_engine
import reindex_hunyuan
import reindex_pause as P


@pytest.fixture(autouse=True)
def folder(tmp_path, monkeypatch):
    monkeypatch.setattr(P, "LOG_DIR", str(tmp_path))
    monkeypatch.setattr(P, "PAUSE_DIR", str(tmp_path / "pauses"))
    monkeypatch.setattr(P, "LOCK_PATH", str(tmp_path / "gpu.lock"))
    monkeypatch.setattr(A, "gpu_used_mb", lambda: 0)


def test_resumes_only_when_the_last_pause_ends(capsys):
    assert A.pause("me", 4) == 0
    assert A.pause("chat about photos", 1) == 0
    A.resume("me", False)
    assert list(P.holders()) == ["chat-about-photos"]
    assert "Still paused by chat-about-photos" in capsys.readouterr().out
    A.resume("chat about photos", False)
    assert P.holders() == {}


def test_resume_everyone_and_expiry():
    P.hold("a", 1), P.hold("b", 1), P.hold("forgotten", -1)
    assert set(P.holders()) == {"a", "b"}
    A.resume("me", True)
    assert P.holders() == {}


def test_name_cannot_leave_the_folder(tmp_path):
    P.hold("../../x", 1)
    assert [f.name for f in (tmp_path / "pauses").iterdir()] == ["x"]


def test_pause_reports_when_gpu_is_not_free_yet(monkeypatch, capsys):
    monkeypatch.setattr(A.time, "sleep", lambda s: None)
    with P.gpu_step():
        assert P.gpu_step_running()
        assert A.pause("me", 1, wait_minutes=0) == 1
        assert "still finishing" in capsys.readouterr().out
    assert not P.gpu_step_running()
    monkeypatch.setattr(A, "gpu_used_mb", lambda: 9000)
    assert A.pause("me", 1) == 1
    assert "something else is using 9000 MiB" in capsys.readouterr().out


def test_lock_is_seen_across_processes_and_dies_with_its_owner():
    code = f"import reindex_pause as P, time; P.LOG_DIR={P.LOG_DIR!r}; P.LOCK_PATH={P.LOCK_PATH!r}\n" \
           "with P.gpu_step(): print('held', flush=True); time.sleep(60)"
    owner = subprocess.Popen([sys.executable, "-c", code], cwd=A.ROOT, stdout=subprocess.PIPE, text=True)
    try:
        assert owner.stdout.readline().strip() == "held"
        assert P.gpu_step_running()
    finally:
        owner.kill()
        owner.wait()
        owner.stdout.close()
    with P.gpu_step(wait=5):
        pass


def test_step_is_started_again_after_a_pause(monkeypatch):
    codes = iter([P.EXIT_CODE, P.EXIT_CODE, 0])
    started = []

    class Step:
        def wait(self):
            self.returncode = next(codes)

    monkeypatch.setattr(A, "wait_for_gpu", lambda: None)
    monkeypatch.setattr(A, "start", lambda name, command: started.append(name) or Step())
    A.run_gpu_step("hunyuan", [], running := [])
    assert started == ["hunyuan"] * 3 and running == []


def test_gpu_engines_stop_before_reading_but_cpu_one_does_not(tmp_path, monkeypatch):
    image = tmp_path / "1.jpg"
    image.write_bytes(b"x")
    started = []
    monkeypatch.setattr(reindex_engine.ocr_engines, "ensure_running", started.append)
    for name in ("ppocr", "glosstrace"):
        row = reindex_engine.ENGINES[name]
        monkeypatch.setitem(reindex_engine.ENGINES, name, (*row[:3], lambda path: ("字",), row[4]))
    P.hold("me", 1)
    with pytest.raises(P.Paused):
        reindex_engine.read_page("glosstrace", str(image))
    with pytest.raises(P.Paused):
        reindex_hunyuan.read_page(str(image))
    assert started == []
    assert reindex_engine.read_page("ppocr", str(image)) == ("字",)
