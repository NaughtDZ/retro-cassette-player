"""代码审查回归测试：逻辑 bug 与新能优化点（不启动 PlayerApp、不碰用户配置/会话）。

覆盖：
 1. 歌词窗静止时不再 25fps 重绘；隐藏停止定时器、显示恢复
 2. 字幕解析：WebVTT cue settings 不混进正文；GBK / UTF-16 编码；LRC offset 正值提前
 3. 字幕嗅探：GBK 内容里的音频文件名同样能认领
 4. 手动选字幕：给非当前曲目指定时不顶掉当前显示的歌词
 5. 暂停态 seek 也会发 position_changed（进度条/LCD/歌词同步移动）
 6. 播放列表模型：随机自动下一首记历史、重排重映射历史、换列表清历史、apply_meta 走索引
 7. 换带动画：插入阶段再收到切歌请求会重新走拔出→插入并再次发出 swap_requested
 8. 播放/暂停键图标在暂停时会重绘；同一秒内的进度变化也会重绘
 9. 底座局部重绘裁剪：只有磁带脏区时不去画 VU 表和旋钮
10. console 面板：右键不会误触 POWER/分区开关；挡位旋钮右键反向
11. 皮肤 PNG 资源缩放缓存

用法（项目根目录）：.venv\\Scripts\\python.exe tests\\verify_review_fixes.py
"""
import os
import sys
import tempfile
import time
import wave

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts"))
os.environ["RETRO_MUTE"] = "1"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from PySide6.QtCore import QEvent, QPoint, QPointF, QSize, Qt       # noqa: E402
from PySide6.QtGui import QImage, QMouseEvent, QPixmap, QRegion   # noqa: E402
from PySide6.QtWidgets import QApplication                        # noqa: E402

qapp = QApplication(sys.argv[:1])

from app.audio_engine import AudioEngine, find_ffmpeg            # noqa: E402
from app.console_window import ConsoleSurface                    # noqa: E402
from app.deck_widget import DeckWidget                           # noqa: E402
from app.lyric_window import LyricWindow, find_subtitle, parse_subtitle  # noqa: E402
from app.playlist_model import PlaylistModel                     # noqa: E402
from app.skin_loader import Skin                                 # noqa: E402
from app.tape_anim import TapeAnimator                           # noqa: E402
from app import tape_fx                                          # noqa: E402

BAD = []


def check(cond, msg):
    print(("OK   " if cond else "FAIL ") + msg)
    if not cond:
        BAD.append(msg)


def pump(sec):
    t = time.time()
    while time.time() - t < sec:
        qapp.processEvents()
        time.sleep(0.005)


SKIN_DIR = os.path.join(ROOT, "skins", "default")
skin = Skin("default", SKIN_DIR)
tmpdir = tempfile.mkdtemp(prefix="retro_review_")


def w(name, data, mode="w", encoding="utf-8"):
    p = os.path.join(tmpdir, name)
    if mode == "wb":
        with open(p, "wb") as f:
            f.write(data)
    else:
        with open(p, "w", encoding=encoding, newline="") as f:
            f.write(data)
    return p


try:
    # ---------------- 1. 歌词窗重绘 ----------------
    class L(LyricWindow):
        paints = 0

        def paintEvent(self, ev):
            L.paints += 1
            super().paintEvent(ev)

    lw = L({"pos": None, "size": [620, 160]})
    lw.lines = [(0.0, 5.0, "hello"), (5.0, 10.0, "world")]
    lw.show()
    lw._pos = 1.0
    pump(0.25)
    L.paints = 0
    pump(0.5)
    check(L.paints == 0, f"歌词静止 0.5s 重绘 {L.paints} 次（应 0）")
    lw.hide()
    check(not lw._tick.isActive(), "歌词窗隐藏后定时器已停止")
    L.paints = 0
    lw.show()
    lw._pos = 6.5
    pump(0.3)
    check(L.paints > 0, f"歌词窗重新显示并切句后恢复重绘（{L.paints} 次）")
    lw.hide()
    lw.close()
    lw.deleteLater()

    # ---------------- 2/3. 字幕解析与嗅探 ----------------
    p_vtt = w("a.vtt", "WEBVTT\r\n\r\n00:00:01.000 --> 00:00:04.000 align:start position:0%\r\nHello world\r\n\r\n"
                      "00:00:05.000 --> 00:00:08.000\r\nSecond line\r\n")
    got = parse_subtitle(p_vtt)
    check(got == [(1.0, 4.0, "Hello world"), (5.0, 8.0, "Second line")],
          f"VTT cue settings 不混入正文 → {got}")

    p_srt = w("a.srt", "1\r\n00:00:01,500 --> 00:00:03,250\r\n第一句\r\n\r\n2\r\n"
                      "00:00:04,000 --> 00:00:06,000\r\n第二句\r\n第二行\r\n")
    got = parse_subtitle(p_srt)
    check(got == [(1.5, 3.25, "第一句"), (4.0, 6.0, "第二句 第二行")],
          f"SRT CRLF 正常解析 → {got}")

    p_gbk = w("g.lrc", "[00:00.50]北京欢迎你\n[00:05.00]第二句歌词\n".encode("gbk"), "wb")
    got = parse_subtitle(p_gbk)
    check([t[2] for t in got] == ["北京欢迎你", "第二句歌词"],
          f"GBK 编码 LRC 不乱码 → {[t[2] for t in got]}")
    p_u16 = w("u.lrc", "[00:01.00]你好\n[00:03.00]世界\n".encode("utf-16"), "wb")
    got = parse_subtitle(p_u16)
    check([t[2] for t in got] == ["你好", "世界"], f"UTF-16 LRC 正常 → {[t[2] for t in got]}")

    p_off = w("o.lrc", "[offset:500]\n[00:10.00]提前半秒\n")
    got = parse_subtitle(p_off)
    check(abs(got[0][0] - 9.5) < 1e-6, f"LRC [offset:+500] 提前 0.5s → {got[0][0]}")
    p_off2 = w("o2.lrc", "[offset:-500]\n[00:10.00]延后半秒\n")
    check(abs(parse_subtitle(p_off2)[0][0] - 10.5) < 1e-6, "LRC [offset:-500] 延后 0.5s")

    # 嗅探：目录里有多个字幕，GBK 字幕内容里出现音频文件名 → 认领它（与 mtime 无关）
    sub_a = w("zzz.lrc", "完全无关的内容\n", "w")
    sub_b = w("claim_gbk.lrc", "北京 song-one 字幕\n".encode("gbk"), "wb")
    audio_dummy = w("song-one.mp3", b"", "wb")
    old = time.time() - 1000
    os.utime(sub_b, (old, old))
    check(find_subtitle(audio_dummy) == sub_b, "GBK 字幕内容含音频文件名也能被嗅探到")

    # 兜底规则：目录里只有唯一一字幕才用；多个都匹配不上时不应该乱挑最新的一份
    d2 = os.path.join(tmpdir, "nomerge")
    os.makedirs(d2, exist_ok=True)
    a_d = os.path.join(d2, "lonely.mp3")
    open(a_d, "wb").close()
    s_only = os.path.join(d2, "only.lrc")
    with open(s_only, "w", encoding="utf-8") as f:
        f.write("毫不相干的歌词\n")
    check(find_subtitle(a_d) == s_only, "目录里只有唯一字幕时作为兜底返回")
    s_extra = os.path.join(d2, "extra.lrc")
    with open(s_extra, "w", encoding="utf-8") as f:
        f.write("另一份也毫不相干\n")
    check(find_subtitle(a_d) is None, "多个字幕都匹配不上时不乱配歌词")

    # ---------------- 4. 手动选字幕不劫持当前歌词 ----------------
    a1 = w("one.mp3", b"", "wb")
    a2 = w("two.mp3", b"", "wb")
    s1 = w("one.lrc", "[00:00.00]一号歌词\n")
    s2 = w("two.lrc", "[00:00.00]二号歌词\n")
    lw2 = LyricWindow({"manual": {}})
    lw2.set_track(a1)
    check(lw2.lines and lw2.lines[0][2] == "一号歌词", "当前曲目加载一号歌词")
    lw2.set_manual_subtitle(a2, s2, reload=False)
    check(lw2.lines[0][2] == "一号歌词", "给非当前曲目指定字幕不顶掉当前歌词")
    check(lw2.conf["manual"].get(a2) == s2, "非当前曲目的指定被记进 manual 映射")
    lw2.set_manual_subtitle(a2, s2, reload=True)
    check(lw2.lines[0][2] == "二号歌词", "reload=True 时切到该曲目字幕")
    lw2.deleteLater()

    # ---------------- 5. 暂停态 seek 发位置信号 ----------------
    ff = find_ffmpeg(os.path.join(ROOT, "tools", "ffmpeg"))
    eng = AudioEngine(ff["dir"])
    sample = os.path.join(ROOT, "tests", "samples", "Alpha", "01 - Alpha One.mp3")
    positions = []
    eng.position_changed.connect(lambda p: positions.append(round(p, 3)))
    eng.load(sample, start_playing=False, offset=0.0)
    pump(0.2)
    check(not eng.playing, "预载态 paused")
    positions.clear()
    eng.seek(3.25)
    pump(0.05)
    check(any(abs(x - 3.25) < 0.01 for x in positions),
          f"暂停态 seek 发出 position_changed → {positions}")
    check(abs(eng.position() - 3.25) < 0.02, f"暂停态 seek 后位置 = {eng.position():.2f}")
    eng.shutdown()

    # ---------------- 6. 播放列表模型 ----------------
    paths = [os.path.join(ROOT, "tests", "fake", f"s{i}.mp3") for i in range(5)]
    m = PlaylistModel()
    m.load_files(paths)
    m.set_loop_mode(PlaylistModel.MODE_SHUFFLE)
    m.set_current(0)
    nxt = m.auto_next_index()
    check(m._shuffle_hist == [0], f"随机自动下一首也记历史 → {m._shuffle_hist}")
    m.set_current(nxt)
    check(m.manual_prev() == 0, "随机播放播完后『上一首』能回到刚才那首")

    m = PlaylistModel()
    m.load_files(paths)
    m.set_loop_mode(PlaylistModel.MODE_SHUFFLE)
    m._shuffle_hist = [0, 2, 4]
    m.set_current(2)
    m.move_track(1, 4)                      # 把第 2 首移到第 5 首之前
    check(m._shuffle_hist == [0, 1, 4], f"重排后随机历史同步重映射 → {m._shuffle_hist}")
    check(m.tracks[m.current].path == paths[2], "重排后 current 仍指向同一首")
    m.load_files(paths[:3])
    check(m._shuffle_hist == [], "换列表后清空随机历史")

    m = PlaylistModel()
    m.load_files(paths)
    m.set_current(1)
    m.move_track(0, 5)                      # 第 1 首移到末尾
    m.apply_meta(paths[1], {"title": "B", "artist": "X", "album": "Y", "duration": 12.5})
    hit = [t for t in m.tracks if t.path == paths[1]][0]
    check(hit.title == "B" and hit.duration == 12.5, "重排后 apply_meta 仍正确命中")
    m.apply_meta(os.path.join(tmpdir, "不存在.mp3"), {"title": "Z"})
    check(all(t.title != "Z" for t in m.tracks), "不存在的路径 apply_meta 被忽略")

    # apply_meta × 2244 提前建索引后 O(1)
    big = PlaylistModel()
    many = [os.path.join(ROOT, "tests", "fake", f"b{i}.mp3") for i in range(2244)]
    big.load_files(many)
    t0 = time.perf_counter()
    for p in many:
        big.apply_meta(p, {"artist": "a", "album": "b", "duration": 1.0})
    dt_ms = (time.perf_counter() - t0) * 1000
    check(dt_ms < 200, f"apply_meta × 2244 用时 {dt_ms:.1f} ms（O(1) 索引；优化前 ~43 ms）")

    # ---------------- 7. 换带动画插入阶段又切歌 ----------------
    a = TapeAnimator()
    fired = []
    a.swap_requested.connect(lambda: fired.append(1))
    a.trigger_swap()
    a.update(0.6, True)                     # EJECT_DUR=0.55 → 进入 inserting
    check(a.mode == "inserting" and len(fired) == 1, "第一轮拔出完成发了一次 swap_requested")
    a.trigger_swap()                        # 用户在插入动画中点下一首
    check(a.mode == "ejecting", "插入阶段再次切歌 → 重新进入 ejecting")
    a.update(0.6, True)
    check(len(fired) == 2, f"第二轮拔出完成再次发出 swap_requested（{len(fired)} 次）")

    # ---------------- 8. set_playing / set_progress 重绘 ----------------
    class D(DeckWidget):
        rects = []

        def paintEvent(self, ev):
            D.rects.append(ev.rect())
            super().paintEvent(ev)

    d = D(skin)
    d._timer.stop()
    d.show()
    pump(0.05)
    D.rects.clear()
    d.set_playing(True)
    pump(0.05)
    btn = skin.rect("btn_play")
    check(any(r.intersects(btn) for r in D.rects), f"set_playing 触发按钮区域重绘 → {D.rects}")
    img_playing = d.grab(btn).toImage()
    D.rects.clear()
    d.set_playing(False)
    pump(0.05)
    img_paused = d.grab(btn).toImage()
    check(img_playing != img_paused, "播放/暂停图标像素确实不同")

    d.set_progress(1.1, 10.0)
    D.rects.clear()
    d.set_progress(1.9, 10.0)              # 同一整秒内
    pump(0.05)
    check(bool(D.rects), "同一整秒内的进度变化也会触发重绘")

    # ---------------- 9. 局部重绘裁剪 ----------------
    class C(DeckWidget):
        calls = {"vu": 0, "knob": 0, "tape": 0}

        def _paint_vu(self, p):
            C.calls["vu"] += 1
            super()._paint_vu(p)

        def _paint_knob(self, p):
            C.calls["knob"] += 1
            super()._paint_knob(p)

        def _paint_tape(self, p):
            C.calls["tape"] += 1
            super()._paint_tape(p)

    c = C(skin)
    c.set_playing(True)
    c.set_progress(4.0, 10.0)
    c._anim.progress = 0.4
    c._timer.stop()
    img = QImage(c.size(), QImage.Format_ARGB32_Premultiplied)
    C.calls = {"vu": 0, "knob": 0, "tape": 0}
    img.fill(0)
    c.render(img, QPoint(0, 0), QRegion(c._tape_rect()))
    check(C.calls == {"vu": 0, "knob": 0, "tape": 1},
          f"只有磁带脏区时跳过 VU 与旋钮 → {C.calls}")
    img2 = QImage(c.size(), QImage.Format_ARGB32_Premultiplied)
    img2.fill(0)
    c.render(img2)
    check(C.calls["vu"] == 1 and C.calls["knob"] == 1, "整窗重绘时 VU 与旋钮照常绘制")
    c.close()
    d.close()

    # ---------------- 10. console 右键 ----------------
    surf = ConsoleSurface(skin, dict(tape_fx.DEFAULTS))
    sw = next(ctl for ctl in surf.controls if ctl.name == "speed")
    surf.values["speed"] = 1.0
    pos = QPointF(sw.rect.center())
    ev = QMouseEvent(QEvent.MouseButtonPress, pos, pos, Qt.RightButton, Qt.RightButton, Qt.NoModifier)
    surf.mousePressEvent(ev)
    check(surf.values["speed"] == 0.0, f"挡位旋钮右键反向 → speed={surf.values['speed']}")
    ev = QMouseEvent(QEvent.MouseButtonPress, pos, pos, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier)
    surf.mousePressEvent(ev)
    check(surf.values["speed"] == 1.0, "挡位旋钮左键正向")

    before_power = surf.total_on
    pp = QPointF(surf.power_rect.center())
    surf.mousePressEvent(QMouseEvent(QEvent.MouseButtonPress, pp, pp, Qt.RightButton, Qt.RightButton, Qt.NoModifier))
    check(surf.total_on == before_power, "右键 POWER 不会把总开关切掉")
    zi = 0
    zr = surf.zone_toggle_rect(zi).center()
    zp = QPointF(zr)
    before_mod = dict(surf.modules)
    surf.mousePressEvent(QMouseEvent(QEvent.MouseButtonPress, zp, zp, Qt.RightButton, Qt.RightButton, Qt.NoModifier))
    check(surf.modules == before_mod, "右键分区开关不会把它切掉")
    surf.mousePressEvent(QMouseEvent(QEvent.MouseButtonPress, pp, pp, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
    check(surf.total_on != before_power, "左键 POWER 正常切换")

    # ---------------- 11. 皮肤 PNG 缩放缓存 ----------------
    pm = QPixmap(80, 40)
    pm.fill(Qt.red)
    s = Skin("t")
    s.assets["x"] = ("pix", pm)
    s._scaled_pixmap("x", QSize(1, 1))
    s._scaled_pixmap("x", QSize(20, 20))
    n1 = len(s._scaled_cache)
    a_pm = s._scaled_pixmap("x", QSize(20, 20))
    b_pm = s._scaled_pixmap("x", QSize(20, 20))
    check(len(s._scaled_cache) == n1 and a_pm is b_pm, f"PNG 缩放结果按 (key,size) 缓存 → {n1} 条")

finally:
    pass

print()
if BAD:
    print(f"FAILED {len(BAD)} 项：")
    for msg in BAD:
        print("  - " + msg)
    sys.exit(1)
print("ALL PASS")
