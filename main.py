"""复古磁带播放器入口：装配音频引擎 / 播放列表模型 / 磁带机窗口 / 练习册悬浮窗。

运行：.venv\\Scripts\\python main.py   （或双击 run.bat）
"""
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.log_util import install_stdout_fallback

install_stdout_fallback()      # pythonw 下把 print 导向 config\app.log，出问题才有迹可查

from PySide6.QtCore import QLockFile, Qt, QTimer
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QFileDialog, QMenu, QMessageBox

from app.audio_engine import AudioEngine, find_ffmpeg
from app.console_window import ConsoleWindow
from app.lyric_window import LyricWindow
from app.deck_widget import DeckWidget
from app import settings as settings_mod
from app.media_info import CoverWorker, ProbeWorker, scan_folder
from app.playlist_io import (PLAYLIST_FILTER, load_playlist, load_session, read_session_tracks,
                             save_m3u, save_session, split_existing)
from app.playlist_model import PlaylistModel
from app.playlist_window import PlaylistWindow
from app.shadow_window import ShadowWindow
from app.skin_loader import Skin

AUDIO_FILTER = ("音频文件 (*.mp3 *.flac *.m4a .aac *.ogg *.opus *.wav *.wma);;所有文件 (*)")


class PlayerApp:
    def __init__(self):
        self.root = os.path.dirname(os.path.abspath(__file__))
        ff = find_ffmpeg(os.path.join(self.root, "tools", "ffmpeg"))
        self.ffprobe_exe = ff["ffprobe"]
        self.ffmpeg_exe = ff["ffmpeg"]
        self.cache_dir = os.path.join(self.root, ".cache", "covers")
        os.makedirs(self.cache_dir, exist_ok=True)
        self.session_path = os.path.join(self.root, ".cache", "session.json")
        # 软件配置：<项目根>\config\settings.json（不写用户目录/系统盘）
        self._had_settings = os.path.isfile(settings_mod.config_path(self.root))
        self.settings = settings_mod.load(self.root)

        self.engine = AudioEngine(ff["dir"])
        self.model = PlaylistModel()
        self.skin_name = str(self.settings.get("skin") or "default")
        self.want_play = True
        self._cover_workers: list[CoverWorker] = []
        self._probe_workers: list[ProbeWorker] = []   # 持有所有在跑的探测线程，直到它自己结束
        self._probe_worker = None

        deck_content = DeckWidget(self._make_skin())
        self.deck_win = ShadowWindow(margin=18, blur=30)
        self.deck_win.add_content(deck_content)
        self.deck = deck_content
        self.pl_win = PlaylistWindow(self._make_skin())
        # 磁带 console 悬浮窗：按底座按钮呼出（默认隐藏）
        self.console_win = ConsoleWindow(self.deck.skin, self.engine.tape_params())
        # 悬浮歌词窗：歌词来自同目录同名 .lrc；conf 由 settings["lyric"] 持久化
        self.lyric_win = LyricWindow(self.settings.get("lyric"), on_change=self._on_lyric_change)
        self.console_win.param_changed.connect(self.on_console_param)
        self.console_win.module_toggled.connect(self.engine.set_tape_module)
        self.console_win.power_toggled.connect(self.engine.set_tape_power)

        # ---------------- 信号装配 ----------------
        self.deck.action.connect(self.on_action)
        self.deck.menu_requested.connect(lambda pos: self.show_menu_at(pos.toPoint()))
        self.engine.position_changed.connect(self.on_position)
        self.engine.track_ended.connect(self.on_track_end)
        self.engine.playing_changed.connect(self.deck.set_playing)   # 播放键状态只认引擎，切歌/换带后不会错位
        self.deck.seek_requested.connect(self.on_seek_requested)
        self.deck.volume_changed.connect(self.engine.set_volume)   # 面板旋钮 → 输出设备音量

        # ---------------- VU 表：按 ~90ms 读 DSP 表头读数 ----------------
        if self.engine.tape_available:
            print(f"[fx] 磁带效果已就绪（延迟 {self.engine.tape_fx.latency_samples()} samples）")
        else:
            print(f"[fx] 磁带效果未启用：{self.engine.tape_fx.reason}")
        self._meter_timer = QTimer(self.deck_win)
        self._meter_timer.setInterval(90)
        self._meter_timer.timeout.connect(self._poll_meters)
        self._meter_timer.start()
        self.model.changed.connect(self._on_model_changed)
        self.model.current_changed.connect(self.pl_win.set_current)   # 切歌只重绘列表两行
        self.pl_win.play_requested.connect(self._play_from_playlist)
        # 播放列表：拖入文件 / 拖动排序 / 行右键三项
        self.pl_win.files_dropped.connect(self.add_files)
        self.pl_win.reorder_requested.connect(self.on_playlist_reorder)
        self.pl_win.props_requested.connect(self.on_track_props)
        self.pl_win.open_folder_requested.connect(self.on_track_folder)
        self.pl_win.pick_subtitle_requested.connect(self.on_track_subtitle)
        self.pl_win.remove_requested.connect(self.on_playlist_remove)
        self.pl_win.key_forwarded.connect(self._forward_key_to_deck)
        self.deck._anim.swap_requested.connect(self._on_swap_fired)

        # ---------------- 初始布局：磁带机居中，练习册在右侧 ----------------
        scr = QApplication.primaryScreen().availableGeometry()
        dw, dh = 960 + 24, 620 + 24
        x = max(0, (scr.width() - dw) // 2)
        y = max(0, (scr.height() - dh) // 2 - 8)
        self.deck_win.move(x, y)
        self.pl_win.move(min(x + dw + 36, scr.right() - 500), y + 48)
        self.deck_win.show()
        self.pl_win.show()

        # ---------------- 恢复配置与上次会话；退出时自动记住 ----------------
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self._save_settings)
            app.aboutToQuit.connect(self._save_session)
            app.aboutToQuit.connect(self._shutdown_workers)
        self._apply_settings()
        self._restore_session()

    # ---------------- 软件配置（<项目根>\config\settings.json） ----------------
    def _apply_settings(self):
        """应用配置里的音量、效果器参数/开关、窗口位置。"""
        s = self.settings
        try:
            self.deck.set_volume(float(s.get("volume", 0.8)))
        except (TypeError, ValueError):
            pass
        fx = s.get("fx") or {}
        for k, v in (fx.get("params") or {}).items():
            try:
                self.engine.set_tape_param(k, float(v))
            except (TypeError, ValueError):
                continue
        for name, on in (fx.get("modules") or {}).items():
            self.engine.set_tape_module(name, bool(on))
        self.engine.set_tape_param("active", 0.0 if fx.get("bypass") else 1.0)

        w = s.get("window") or {}
        pos = settings_mod.window_pos(s, "deck")
        if pos is not None:
            self.deck_win.move(*pos)
        # 置顶与可见性都按配置恢复。以前只在 playlist_topmost 为真时才处理，
        # 用户把置顶关掉或隐藏列表后，下次启动又会被强行打开并置顶。
        flags = self.pl_win.windowFlags()
        if w.get("playlist_topmost", True):
            flags |= Qt.WindowStaysOnTopHint
        else:
            flags &= ~Qt.WindowStaysOnTopHint
        if flags != self.pl_win.windowFlags():
            self.pl_win.setWindowFlags(flags)
        if w.get("playlist_visible", True):
            self.pl_win.show()
        else:
            self.pl_win.hide()

        # 歌词窗：恢复样式、位置、可见性（首次运行不显示）
        ly = s.get("lyric") or {}
        self.lyric_win.apply(ly)
        if ly.get("pos"):
            try:
                self.lyric_win.move(int(ly["pos"][0]), int(ly["pos"][1]))
            except (TypeError, ValueError, IndexError):
                pass
        if ly.get("enabled"):
            self._sync_lyric_track()
            self.lyric_win.show()

    # ---------------- 悬浮歌词 ----------------
    def _sync_lyric_track(self, force=False):
        """把当前曲目交给歌词窗（会嗅探目录里的字幕）。

        同一首不重复扫描——目录里字幕多的时候，每次 changed 都扫一遍没有必要。
        """
        cur = self.model.current
        path = self.model.tracks[cur].path if 0 <= cur < len(self.model.tracks) else None
        if not force and path == getattr(self, "_lyric_track_path", object()):
            return
        self._lyric_track_path = path
        if path:
            t = self.model.tracks[cur]
            self.lyric_win.set_track(path, t.title)
        else:
            self.lyric_win.set_track(None)

    def _rescan_subtitles(self):
        """导入目录/音频、打开播放列表、启动恢复之后调用：重扫当前曲目的字幕。"""
        self._lyric_track_path = object()      # 清掉去重标记，强制重新嗅探
        self._sync_lyric_track(force=True)

    def _on_model_changed(self):
        """列表内容变了（导入/加文件/打开列表/重排）：重建列表并重扫字幕。"""
        self.pl_win.rebuild(self.model.tracks, self.model.current)
        self._sync_lyric_track()

    def _on_lyric_change(self, conf):
        """歌词窗自身改动（拖动/缩放/右键菜单）后立刻落盘，避免非正常退出丢设置。"""
        self.settings["lyric"] = dict(conf or {})
        settings_mod.save(self.root, self.settings)

    def _toggle_lyric(self, on):
        self.lyric_win.set_conf(enabled=bool(on))
        if on:
            self._sync_lyric_track()
            self.lyric_win.show()
        else:
            self.lyric_win.hide()

    def _toggle_lyric_transparent(self, on):
        """鼠标穿透：开了之后歌词窗收不到鼠标事件，只能从本菜单关掉。"""
        self.lyric_win.set_conf(transparent=bool(on))

    # ---------------- 播放列表：排序与行操作 ----------------
    def on_playlist_reorder(self, src, dst):
        if self.model.move_track(src, dst):
            # model.changed 已经触发 _on_model_changed（重建列表），这里不再重复 rebuild；
            # 只清选择——下标整体变了，旧选择不再指着原来那几首
            self.pl_win.clear_selection()

    def _play_from_playlist(self, idx):
        """列表里双击某行 = 播放它：即便当前处于暂停/停止态，也要真的开始播放。

        以前直接连到 _play_index，而它用 self.want_play 决定 start_playing——
        暂停后 want_play=False，于是双击新曲目只换标签不出声。
        """
        n = len(self.model.tracks)
        if not (0 <= idx < n):
            return
        self.want_play = True
        self._play_index(idx)

    def _forward_key_to_deck(self, ev):
        """焦点在播放列表上时，未处理的按键转给底座，快捷键手感保持一致。"""
        self.deck.keyPressEvent(ev)

    def on_track_props(self, row):
        if not (0 <= row < len(self.model.tracks)):
            return
        t = self.model.tracks[row]
        try:
            size = os.path.getsize(t.path)
        except OSError:
            size = 0
        ext = os.path.splitext(t.path)[1].lower().lstrip(".")
        dur = float(t.duration or 0.0)
        info = [
            f"标题：{t.title}",
            f"艺术家：{t.artist or '—'}",
            f"专辑：{t.album or '—'}",
            f"时长：{int(dur // 60)}:{int(dur % 60):02d}",
            f"格式：{ext or '—'}",
            f"大小：{size / 1048576:.2f} MB" if size else "大小：—",
            "",
            f"路径：\n{t.path}",
        ]
        QMessageBox.information(self.deck_win, "曲目属性", "\n".join(info))

    def on_track_folder(self, row):
        if not (0 <= row < len(self.model.tracks)):
            return
        p = os.path.normpath(self.model.tracks[row].path)
        try:
            if os.name == "nt":
                subprocess.Popen(["explorer", "/select,", p])
            else:
                subprocess.Popen(["xdg-open", os.path.dirname(p)])
        except OSError as e:
            print(f"[playlist] 打开文件夹失败：{e}")

    def on_track_subtitle(self, row):
        if not (0 <= row < len(self.model.tracks)):
            return
        t = self.model.tracks[row]
        p, _f = QFileDialog.getOpenFileName(
            self.deck_win, "选择字幕文件", os.path.dirname(t.path),
            "字幕 (*.lrc *.srt *.vtt *.ass *.ssa);;所有文件 (*)")
        if not p:
            return
        is_current = row == self.model.current
        # 只有给"正在播的这首"选字幕才立刻切换显示；给别的曲目选只是登记，
        # 不能把当前这首歌正在显示的歌词顶掉（以前 set_manual_subtitle 会无条件 set_track）
        self.lyric_win.set_manual_subtitle(t.path, p, reload=is_current)
        if is_current:
            if not self.lyric_win.isVisible():
                self._toggle_lyric(True)
        else:
            QMessageBox.information(
                self.deck_win, "手动选择字幕",
                f"已为《{t.title}》指定字幕：\n{os.path.basename(p)}\n\n播放这首时生效。")

    def on_playlist_remove(self, rows, confirm=None):
        """把选中的曲目移出播放列表（只动列表，不碰磁盘上的文件）。

        单首是明确点了菜单项，直接执行；多首时先问一句，免得 Ctrl+A 之后一个手滑清空列表。
        """
        n = len(self.model.tracks)
        rows = sorted({int(r) for r in rows if 0 <= int(r) < n})
        if not rows:
            return
        if confirm is None:
            confirm = len(rows) > 1
        if confirm:
            ans = QMessageBox.question(
                self.deck_win, "移出播放列表",
                f"把选中的 {len(rows)} 首从播放列表移除？\n"
                "只是从列表里拿掉，磁盘上的文件不会被删除。",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if ans != QMessageBox.Yes:
                return
        cur = self.model.current
        dropped_current = 0 <= cur < n and cur in rows
        if dropped_current:
            # 正在放的那首被移走：把磁带取下来，否则按下播放会去 resume 一个
            # 列表里已经不存在的文件（列表和声音对不上）
            self.engine.unload()
            self.want_play = False
            self.deck.set_playing(False)
        removed = self.model.remove_indices(rows)      # 内部发 changed → 重建列表
        self.pl_win.clear_selection()
        if dropped_current and 0 <= self.model.current < len(self.model.tracks):
            # 画面换成"下一首待播"的磁带（标签/封面/歌词跟上，但不起播）
            t = self.model.tracks[self.model.current]
            sub = " · ".join(x for x in (t.artist, t.album) if x)
            self.deck.set_labels(t.title, sub)
            self.deck.set_progress(0.0, t.duration)
            self._cover_for(t.path)
            self.lyric_win.set_track(t.path, t.title)
        print(f"[playlist] 已从列表移出 {removed} 首（剩余 {len(self.model.tracks)} 首）")

    def _save_settings(self):
        """退出时把音量、皮肤、效果器参数与开关、窗口位置写进配置文件。"""
        s = dict(self.settings)
        s["version"] = 1
        s["volume"] = round(float(self.deck.volume), 3)
        s["skin"] = self.skin_name
        s["fx"] = {
            "bypass": float(self.engine.tape_params().get("active", 1.0)) <= 0.5,
            "params": {k: round(float(v), 4) for k, v in self.engine.export_tape_params().items()},
            "modules": self.engine.tape_modules(),
        }
        s["window"] = {
            "deck": [self.deck_win.x(), self.deck_win.y()],
            "console": [self.console_win.x(), self.console_win.y()],
            "console_visible": bool(self.console_win.isVisible()),
            "playlist_topmost": bool(self.pl_win.windowFlags() & Qt.WindowStaysOnTopHint),
            "playlist_visible": bool(self.pl_win.isVisible()),
        }
        s["lyric"] = dict(self.lyric_win.snapshot() or {})
        if settings_mod.save(self.root, s):
            print(f"[config] 已保存到 {settings_mod.config_path(self.root)}")

    # ---------------- 播放列表持久化 ----------------
    def _save_session(self):
        """退出时记住播放会话（列表 / 当前曲目 / 模式 / 进度）。

        音量与效果器参数不在这里——它们属于软件配置，写在 config\\settings.json。
        """
        try:
            pos = self.engine.position() if self.engine.path else 0.0
            save_session(self.session_path, self.model.tracks, self.model.current,
                         self.model.loop_mode, pos)
        except Exception as e:
            print(f"[session] 保存失败：{e}")

    def _restore_session(self):
        """启动时恢复上次的列表与模式（不自动出声，只把磁带上带画面准备好）。

        元数据优先用会话快照回填，因此上千首的列表也能秒开；只有快照里缺元数据的
        前若干首会补探测，其余等真正播放到它时再读，不会一启动就后台扫盘。
        """
        data = load_session(self.session_path)
        if not data:
            return
        if not self._had_settings:
            # 首次运行（还没有配置文件）：把旧会话里的音量与效果器参数继承过来，之后各归各处
            vol = data.get("volume")
            if vol is not None:
                try:
                    self.deck.set_volume(float(vol))
                except (TypeError, ValueError):
                    pass
            tape = data.get("tape")
            if isinstance(tape, dict):
                for k, v in tape.items():
                    try:
                        self.engine.set_tape_param(k, float(v))
                    except (TypeError, ValueError):
                        continue
        entries = read_session_tracks(data)
        ok, missing = split_existing([e["path"] for e in entries])
        if missing:
            print(f"[session] 跳过 {len(missing)} 个已不存在或已移动的文件")
        keep = {os.path.abspath(p) for p in ok}
        entries = [e for e in entries if os.path.abspath(e["path"]) in keep]
        if not entries:
            return
        self.model.load_files([e["path"] for e in entries])
        self._apply_session_meta(entries)
        mode = int(data.get("loop_mode") or 0)
        self.model.set_loop_mode(mode)
        self.deck.set_loop_mode(mode)
        # 注意不能用 `data.get("current") or -1`：索引 0 是合法值但 falsy，
        # 会被 `or` 吃掉，导致"上次停在第 1 首"时整个恢复分支被跳过。
        cur_raw = data.get("current")
        cur = int(cur_raw) if cur_raw is not None else -1
        if 0 <= cur < len(self.model.tracks):
            self.model.set_current(cur)
            t = self.model.tracks[cur]
            sub = " · ".join(x for x in (t.artist, t.album) if x)
            self.deck.set_labels(t.title, sub)
            position = float(data.get("position") or 0.0)
            self.deck.set_progress(position, t.duration)
            self._cover_for(t.path)
            self.want_play = False
            self.deck.set_playing(False)
            self._preload(t, position)
        print(f"[session] 已恢复播放列表：{len(entries)} 首，模式 {mode}"
              f"（当前第 {cur + 1} 首，进度 {float(data.get('position') or 0.0):.1f}s）")
        # 恢复完列表再同步字幕：_apply_settings 跑在 _restore_session 之前，
        # 那时 model 还是空的，同步只会拿到 None。这里补一次（同一首会去重）。
        # 只调 _rescan_subtitles 一次即可：它内部就是 forced sync（以前这里连着调了两次，扫两遍盘）。
        self._rescan_subtitles()

    def _preload(self, track, position):
        """把上次的曲目与进度装进引擎但不发声：按下播放键即可从原处继续。

        只解码不投递（``start_playing=False``），所以启动时不会出声；
        顺带把首段 PCM 备好，按播放时起声更快。
        """
        try:
            self.engine.load(track.path, start_playing=False, offset=max(0.0, float(position)))
            self.deck.set_progress(max(0.0, float(position)), track.duration)
        except Exception as e:
            print(f"[session] 预载 {track.path} 失败：{e}")

    SESSION_PROBE_LIMIT = 60

    def _apply_session_meta(self, entries):
        """把会话快照写回模型；快照缺失的曲目只补探测前若干首。"""
        need = []
        for e in entries:
            if e.get("duration"):
                self.model.apply_meta(e["path"], {
                    "title": e.get("title") or None,
                    "artist": e.get("artist", ""),
                    "album": e.get("album", ""),
                    "duration": float(e["duration"]),
                })
            else:
                need.append(e["path"])
        if not need:
            print(f"[session] 元数据全部来自快照，无需探测（{len(entries)} 首）")
            return
        self._probe(need[:self.SESSION_PROBE_LIMIT])
        rest = len(need) - self.SESSION_PROBE_LIMIT
        if rest > 0:
            print(f"[session] 另有 {rest} 首元数据留到播放时再读取")

    def open_playlist_file(self):
        """从 m3u8 / m3u / json 载入播放列表。"""
        f, _sel = QFileDialog.getOpenFileName(self.deck_win, "打开播放列表", "", PLAYLIST_FILTER)
        if not f:
            return
        try:
            paths = load_playlist(f)
        except Exception as e:
            QMessageBox.warning(self.deck_win, "打开播放列表", f"读取失败：{e}")
            return
        ok, missing = split_existing(paths)
        if missing:
            print(f"[playlist] 跳过 {len(missing)} 个不存在的文件")
        if not ok:
            QMessageBox.information(self.deck_win, "打开播放列表", "列表里没有可用的音频文件。")
            return
        self.want_play = True
        self.load_files(ok)

    def save_playlist_file(self):
        """把当前列表存成 M3U8（UTF-8，别的播放器也能读）。"""
        if not self.model.tracks:
            QMessageBox.information(self.deck_win, "保存播放列表", "当前播放列表是空的。")
            return
        f, _sel = QFileDialog.getSaveFileName(self.deck_win, "保存播放列表",
                                              "播放列表.m3u8", PLAYLIST_FILTER)
        if not f:
            return
        if not os.path.splitext(f)[1]:
            f += ".m3u8"
        try:
            save_m3u(f, self.model.tracks)
        except Exception as e:
            QMessageBox.warning(self.deck_win, "保存播放列表", f"写入失败：{e}")
            return
        print(f"[playlist] 已保存 {len(self.model.tracks)} 首 → {f}")

    # ---------------- 皮肤 ----------------
    def _make_skin(self):
        d = os.path.join(self.root, "skins", self.skin_name)
        return Skin(self.skin_name, d if os.path.isdir(d) else None)

    def apply_skin(self, name):
        self.skin_name = name
        self.deck.set_skin(Skin(name, os.path.join(self.root, "skins", name)))
        self.console_win.set_skin(self.deck.skin)          # console 面板跟着换皮
        self.pl_win.paper.set_skin(self.deck.skin)         # 播放列表也跟着换皮

    # ---------------- 磁带 console ----------------
    def on_console_param(self, name, value):
        self.engine.set_tape_param(name, value)
        if name == "bias":
            # 自动校准开启时 DSP 会用"按机型/带速算出的偏磁"覆盖手动值，
            # 所以用户一拧偏磁就切到手动档，并且让面板上的 AUTO CAL 跟着变。
            self.engine.set_tape_param("auto_cal", 0.0)
            tp = self.engine.tape_params()
            self.console_win.set_values({"auto_cal": tp.get("auto_cal", 0.0)})

    def toggle_console(self):
        """在磁带机旁显示/隐藏 console 面板（屏幕放不下就翻到另一侧）。"""
        if self.console_win.isVisible():
            self.console_win.hide()
            return
        tp = self.engine.tape_params()
        self.console_win.sync_state(tp, self.engine.tape_modules(),
                                    float(tp.get("active", 1.0)) > 0.5)
        self.console_win.adjustSize()
        saved = settings_mod.window_pos(self.settings, "console")
        if saved is not None:
            self.console_win.move(*saved)
            self.console_win.show()
            self.console_win.raise_()
            return
        scr = QApplication.primaryScreen().availableGeometry()
        dg = self.deck_win.geometry()
        w = self.console_win.width()
        x = dg.right() + 24
        if x + w > scr.right():
            x = dg.left() - w - 24
        x = max(scr.left() + 8, x)
        y = max(scr.top() + 8, min(dg.top(), scr.bottom() - self.console_win.height() - 8))
        self.console_win.move(x, y)
        self.console_win.show()
        self.console_win.raise_()

    # ---------------- 播放列表装载 ----------------
    def _refresh_list(self):
        self.pl_win.rebuild(self.model.tracks, self.model.current)

    def load_files(self, paths):
        if not paths:
            return
        self.model.load_files(paths)
        self.pl_win.clear_selection()      # 整个列表换掉了，旧的选择没有意义
        self._probe([t.path for t in self.model.tracks])
        if self.model.current < 0 and self.model.tracks:
            self.want_play = True
            self._play_index(0)

    def add_files(self, paths):
        before = len(self.model.tracks)
        self.model.add_files(paths)
        if len(self.model.tracks) > before:
            self._probe([t.path for t in self.model.tracks[before:]])

    def _probe(self, paths):
        """批量探测元数据（后台线程逐个 ffprobe，逐条回灌模型）。

        ★ 必须持有每个 ProbeWorker 的引用直到它自己结束：QThread 在**仍在运行时**
        被垃圾回收会让进程直接 abort——症状就是"添加文件夹时闪退"（上一批探测还在跑，
        新一批把旧线程唯一的引用覆盖掉，旧线程随即被回收）。也绝不强杀旧线程，让它跑完。
        """
        paths = list(paths or [])
        if not paths:
            return
        w = ProbeWorker(self.ffprobe_exe, paths)
        w.one.connect(lambda p, meta: self.model.apply_meta(p, meta))
        w.finished.connect(self._reap_workers)
        self._probe_workers.append(w)   # 先入列再 start，任何时刻都有引用兜底
        self._probe_worker = w          # 兼容旧引用（测试脚本会等它）
        self._reap_workers()            # 顺手回收已经结束的旧 worker
        w.start()

    def _reap_workers(self):
        """清掉**已经结束**的线程引用。

        判断必须用 isFinished() 而不是 not isRunning()：QThread.start() 是异步的，
        刚 start 的线程在下一行 isRunning() 仍可能是 False，用它筛会把新线程当场丢掉，
        于是又回到"运行中被 GC → 进程 abort"。
        """
        self._probe_workers = [w for w in self._probe_workers if not w.isFinished()]
        self._cover_workers = [w for w in self._cover_workers if not w.isFinished()]

    def _shutdown_workers(self):
        """退出前让后台线程收尾：带着运行中的 QThread 退进程会直接 abort。

        先请求取消（探测线程每个文件之间会检查），再限时等待；实在不结束也不强杀
        —— 宁可多等一会儿，也不要留一个运行中的线程给解释器收拾。
        """
        try:
            self.engine.shutdown()          # 掐掉 ffmpeg 解码进程，别在后台残留
        except Exception as e:
            print(f"[audio] 退出清理失败：{e}")
        workers = list(self._probe_workers) + list(self._cover_workers)
        for w in workers:
            try:
                if hasattr(w, "cancel"):
                    w.cancel()
            except Exception:
                pass
        deadline = time.monotonic() + 3.0
        for w in workers:
            try:
                if w.isRunning():
                    w.wait(max(0, int((deadline - time.monotonic()) * 1000)))
            except Exception:
                pass

    # ---------------- 封面 ----------------
    def _cover_for(self, path):
        path = str(path)
        for w in self._cover_workers:            # 同一首已经在抽了就别重复开线程
            if w.path == path and not w.isFinished():
                return
        w = CoverWorker(self.ffmpeg_exe, self.cache_dir, path)
        w.ready.connect(self._on_cover_ready)
        w.finished.connect(self._reap_workers)
        self._cover_workers.append(w)
        w.start()                                # 先入列再 start：保证时刻有引用

    def _on_cover_ready(self, path, pm):
        cur = self.model.current
        if 0 <= cur < len(self.model.tracks) and self.model.tracks[cur].path == str(path):
            self.deck.set_cover(pm)

    # ---------------- 播放控制 ----------------
    def _play_index(self, idx, burst=0):
        n = len(self.model.tracks)
        if not (0 <= idx < n):
            return
        eject = self.model.needs_eject(self.model.current, idx)
        self.model.set_current(idx)
        t = self.model.tracks[idx]
        if not t.duration and not any(w.isRunning() for w in self._probe_workers):
            self._probe([t.path])              # 单曲补读（已有全量探测在跑就不重复开）
        sub = " · ".join(x for x in (t.artist, t.album) if x)
        self.deck.set_labels(t.title, sub)
        self._cover_for(t.path)
        self.lyric_win.set_track(t.path, t.title)   # 换歌就重新嗅探字幕
        for j in (idx - 1, idx + 1):          # 预热相邻曲目封面缓存
            if 0 <= j < n and j != idx:
                self._cover_for(self.model.tracks[j].path)
        if eject:
            if self.engine.playing:
                self.engine.pause()           # 旧带拔出时停播
            self.deck.trigger_swap()          # 换带动画；_on_swap_fired 时起播新带
        else:
            self.engine.load(t.path, start_playing=self.want_play)
            if burst:
                self.deck.seek_burst(burst)

    def _on_swap_fired(self):
        cur = self.model.current
        if 0 <= cur < len(self.model.tracks):
            t = self.model.tracks[cur]
            self.engine.load(t.path, start_playing=self.want_play)
            self.deck.set_progress(0.0, t.duration)

    def on_position(self, pos):
        cur = self.model.current
        self.lyric_win.set_position(pos)      # 歌词按播放位置滚动
        if 0 <= cur < len(self.model.tracks):
            self.deck.set_progress(pos, self.model.tracks[cur].duration)

    def _poll_meters(self):
        """把 DSP 表头读数喂给主界面 VU 表；没在播放就送零值让指针回落。"""
        if self.engine.playing:
            self.deck.set_meters(self.engine.tape_meters())
        else:
            self.deck.set_meters({})

    def on_seek_requested(self, seconds):
        """观察窗进度条拖动结束：跳转到该位置（暂停态只移动位置，不自动起播）。"""
        if self.engine.path is None:
            return
        cur = self.model.current
        dur = self.model.tracks[cur].duration if 0 <= cur < len(self.model.tracks) else 0.0
        old = self.engine.position()
        t = max(0.0, min(float(seconds), dur - 0.15)) if dur > 0.3 else max(0.0, float(seconds))
        self.engine.seek(t)
        self.deck.set_progress(t, dur)
        self.deck.seek_burst(1 if t >= old else -1, 2.6)

    def on_track_end(self):
        failed = self.engine.failed
        if failed:
            print(f"[player] 解码失败，跳过：{self.engine.path}")
        j = self.model.auto_next_index()
        n = len(self.model.tracks)
        if failed and (j < 0 or j == self.model.current):
            # 解码失败要跳过坏文件继续播；但列表里只剩这一首时没有"下一首"可跳，
            # 直接停下来——否则 单曲循环/列表循环 会对着坏文件无限重试（空转 + 反复报错）。
            j = (max(0, self.model.current) + 1) % n if n > 1 else -1
        if j < 0:
            self.want_play = False
            self.deck.set_playing(False)
            return
        self.want_play = True
        self._play_index(j)

    def toggle_play(self):
        if not self.model.tracks:
            return
        if self.engine.path is None or self.model.current < 0:
            # 没有预载过的曲目：优先从上次记住的那首开始，而不是永远第 0 首
            self.want_play = True
            idx = self.model.current if 0 <= self.model.current < len(self.model.tracks) else 0
            self._play_index(idx)
            return
        if self.engine.playing:
            self.engine.pause()
            self.want_play = False
            self.deck.set_playing(False)
        else:
            self.engine.resume()
            self.want_play = True
            self.deck.set_playing(True)

    def on_action(self, a):
        n = len(self.model.tracks)
        if a == "toggle_play":
            self.toggle_play()
        elif a == "next" and n:
            self._play_index(self.model.manual_next(), burst=+1)
        elif a == "prev" and n:
            self._play_index(self.model.manual_prev(), burst=-1)
        elif a == "stop":
            if self.engine.path is not None:
                cur = self.model.current
                dur = self.model.tracks[cur].duration if 0 <= cur < n else 0.0
                self.engine.stop()
                self.deck.set_progress(0.0, dur)
            self.want_play = False
            self.deck.set_playing(False)
        elif a == "loop":
            m = (self.model.loop_mode + 1) % 4        # 顺序 → 单曲 → 列表 → 随机
            self.model.set_loop_mode(m)
            self.deck.set_loop_mode(m)
        elif a == "min":
            self.deck_win.showMinimized()
        elif a == "list":
            if self.pl_win.isVisible():
                self.pl_win.hide()
            else:
                self.pl_win.show()
                self.pl_win.raise_()
        elif a == "console":
            self.toggle_console()
        elif a == "close":
            QApplication.instance().quit()
        elif a == "seek_fwd" and self.engine.path is not None:
            cur = self.model.current
            dur = self.model.tracks[cur].duration if 0 <= cur < n else 0.0
            target = min(self.engine.position() + 5, max(0.0, dur - 0.2)) if dur > 0 else self.engine.position() + 5
            self.engine.seek(target)
            self.deck.seek_burst(+1, 2.2)
        elif a == "seek_back" and self.engine.path is not None:
            self.engine.seek(max(0.0, self.engine.position() - 5))
            self.deck.seek_burst(-1, 2.2)

    # ---------------- 菜单 ----------------
    def show_menu_at(self, pos):
        menu = QMenu()
        act_open_f = menu.addAction("打开文件…")
        act_open_d = menu.addAction("打开文件夹…")
        act_add = menu.addAction("添加到播放列表…")
        menu.addSeparator()
        act_pl_open = menu.addAction("打开播放列表…")
        act_pl_save = menu.addAction("保存播放列表…")
        menu.addSeparator()

        skins_dir = os.path.join(self.root, "skins")
        sm = QMenu("皮肤", menu)
        for name in Skin.list_packs(skins_dir):
            a = sm.addAction(name)
            a.setCheckable(True)
            a.setChecked(name == self.skin_name)
            a.triggered.connect(lambda _c=False, n=name: self.apply_skin(n))
        menu.addMenu(sm)

        topmost = bool(self.pl_win.windowFlags() & Qt.WindowStaysOnTopHint)
        act_top = menu.addAction("播放列表窗口置顶")
        act_top.setCheckable(True)
        act_top.setChecked(topmost)
        act_lyric = menu.addAction("悬浮歌词")
        act_lyric.setCheckable(True)
        act_lyric.setChecked(self.lyric_win.isVisible())
        act_lyr_through = menu.addAction("歌词窗鼠标穿透（只能在此解除）")
        act_lyr_through.setCheckable(True)
        act_lyr_through.setChecked(bool(self.lyric_win.conf.get("transparent")))
        act_about = menu.addAction("关于")

        def do_open_files():
            files, _f = QFileDialog.getOpenFileNames(self.deck_win, "打开音频文件", "", AUDIO_FILTER)
            if files:
                self.load_files(files)

        def do_add_files():
            files, _f = QFileDialog.getOpenFileNames(self.deck_win, "添加音频文件", "", AUDIO_FILTER)
            if files:
                self.add_files(files)

        act_open_f.triggered.connect(do_open_files)
        act_open_d.triggered.connect(
            lambda: (lambda d: self.load_files(scan_folder(d)))(QFileDialog.getExistingDirectory(self.deck_win, "打开文件夹")))
        act_add.triggered.connect(do_add_files)
        act_pl_open.triggered.connect(self.open_playlist_file)
        act_pl_save.triggered.connect(self.save_playlist_file)
        act_top.triggered.connect(lambda: self._toggle_pl_topmost())
        act_lyric.triggered.connect(lambda checked: self._toggle_lyric(checked))
        act_lyr_through.triggered.connect(lambda checked: self._toggle_lyric_transparent(checked))
        act_about.triggered.connect(
            lambda: QMessageBox.about(self.deck_win, "复古磁带播放器",
                                      "复古磁带播放器 v1.2.2\n"
                                      "底层：ffmpeg 解码 · PySide6 矢量界面 · Dusk TapeMachine DSP\n"
                                      "皮肤包目录：skins\\\n"
                                      "字幕：音频同目录的 .lrc / .srt / .vtt / .ass / .ssa"))

        menu.exec(pos)

    def _toggle_pl_topmost(self):
        flags = self.pl_win.windowFlags()
        if flags & Qt.WindowStaysOnTopHint:
            flags &= ~Qt.WindowStaysOnTopHint
        else:
            flags |= Qt.WindowStaysOnTopHint
        self.pl_win.setWindowFlags(flags)
        self.pl_win.show()


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("Retro Cassette Player")
    # 单实例：两个播放器同时开着会同时出声，听感就是"两个音轨"——
    # 用户很难分辨这到底是程序 bug 还是自己多开了。锁文件放在 .cache 下，
    # QLockFile 会核对进程是否存活，上次崩溃留下的陈旧锁会被自动接管。
    lock_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".cache")
    try:
        os.makedirs(lock_dir, exist_ok=True)
    except OSError:
        pass
    lock = QLockFile(os.path.join(lock_dir, "app.lock"))
    lock.setStaleLockTime(30_000)
    if not lock.tryLock(100):
        QMessageBox.information(None, "复古磁带播放器",
                                "播放器已经在运行了。\n\n"
                                "如果没看到窗口，请先在任务管理器里结束残留的进程再打开。")
        return
    ico = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icon.ico")
    if os.path.isfile(ico):
        app.setWindowIcon(QIcon(ico))         # 任务栏 / 快捷方式图标
    PlayerApp()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
