"""播放列表模型：曲目队列 + 播放模式（顺序/单曲/列表/随机） + 换带判定。"""
import os
import random

from PySide6.QtCore import QObject, QTimer, Signal


class Track:
    __slots__ = ("path", "title", "artist", "album", "duration")

    def __init__(self, path):
        self.path = str(path)
        stem = os.path.splitext(os.path.basename(path))[0]
        import re
        self.title = re.sub(r"^\s*\d{1,3}\s*[-._]\s*", "", stem).strip() or stem
        self.artist = ""
        self.album = ""
        self.duration = 0.0


class PlaylistModel(QObject):
    changed = Signal()            # 曲目内容（集合 / 元数据）变化
    current_changed = Signal(int)  # 仅当前曲目变化：列表只需重绘两行，不必整体重排

    MODE_SEQUENCE = 0            # 顺序播放（播完停止）
    MODE_REPEAT_ONE = 1          # 单曲循环
    MODE_REPEAT_ALL = 2          # 列表循环
    MODE_SHUFFLE = 3             # 随机播放

    def __init__(self, parent=None):
        super().__init__(parent)
        self.tracks: list[Track] = []
        self.current = -1
        self.loop_mode = self.MODE_SEQUENCE
        self._shuffle_hist: list[int] = []    # 随机模式下的播放历史（供"上一首"回退）
        self._by_path = None                  # {path: index} 惰性索引：apply_meta 不再 O(n) 线性扫
        # 批量探测元数据时合并刷新：否则上千首会触发上千次列表重建
        self._meta_dirty = False
        self._meta_timer = QTimer(self)
        self._meta_timer.setSingleShot(True)
        self._meta_timer.setInterval(200)
        self._meta_timer.timeout.connect(self._flush_meta)

    # ---------------- 装载 ----------------
    def load_files(self, paths):
        seen, tracks = set(), []
        for p in paths:
            p = str(p)
            if p not in seen:
                seen.add(p)
                tracks.append(Track(p))
        self.tracks = tracks
        self.current = -1
        self._shuffle_hist.clear()        # 旧列表的下标在新列表里没有意义
        self._by_path = None
        self.changed.emit()

    def add_files(self, paths):
        existing = {t.path for t in self.tracks}
        added = False
        for p in paths:
            p = str(p)
            if p not in existing:
                existing.add(p)
                self.tracks.append(Track(p))
                added = True
        if added:
            self._by_path = None
            self.changed.emit()

    def _path_index(self):
        """惰性构建 path → index；任何结构变化（增删/重排/换列表）后置 None 重建。"""
        if self._by_path is None:
            self._by_path = {t.path: i for i, t in enumerate(self.tracks)}
        return self._by_path

    def move_track(self, src, dst):
        """把 src 处的曲目移到 dst 处（dst 是"插入到这份下标之前"，可为 len）。

        返回是否真的动了。当前曲目的下标会跟着对应那一首走，不会跳歌。
        """
        n = len(self.tracks)
        if not (0 <= src < n) or not (0 <= dst <= n):
            return False
        if src == dst or src + 1 == dst:
            return False
        t = self.tracks.pop(src)
        if dst > src:
            dst -= 1
        dst = max(0, min(len(self.tracks), dst))
        self.tracks.insert(dst, t)

        def adjust(i):
            if i == src:
                return dst
            if src < i <= dst:
                return i - 1
            if dst <= i < src:
                return i + 1
            return i

        if self.current >= 0:
            self.current = adjust(self.current)
        # 随机历史里的下标同样要跟着移动，否则"上一首"会跳到别的曲目上
        self._shuffle_hist = [adjust(h) for h in self._shuffle_hist]
        self._by_path = None
        self.changed.emit()
        return True

    def remove_indices(self, indices):
        """把若干首从列表里拿掉（下标可乱序、可重复）。返回实际移除的首数。

        当前曲目的处理：没被删就跟着下标前移；被删了就指到"原位置往后第一个幸存者"，
        后面没有就退到前面最近的一个——这样删掉正在放的那首后，列表高亮停在自然的下一首，
        不会突然跳到第 1 首。随机播放历史里的下标也会重映射，被删的那些直接丢掉。
        """
        n = len(self.tracks)
        dead = {int(i) for i in indices if 0 <= int(i) < n}
        if not dead:
            return 0
        remap, kept = {}, []
        for i, t in enumerate(self.tracks):
            if i in dead:
                continue
            remap[i] = len(kept)
            kept.append(t)
        cur = self.current
        if cur < 0 or not kept:
            new_cur = -1
        elif cur in remap:
            new_cur = remap[cur]
        else:
            after = [i for i in range(cur + 1, n) if i in remap]
            before = [i for i in range(cur - 1, -1, -1) if i in remap]
            if after:
                new_cur = remap[after[0]]
            elif before:
                new_cur = remap[before[0]]
            else:
                new_cur = -1
        self.tracks = kept
        self.current = new_cur
        self._shuffle_hist = [remap[h] for h in self._shuffle_hist if h in remap]
        self._by_path = None
        self.changed.emit()
        return len(dead)

    def apply_meta(self, path, meta):
        idx = self._path_index().get(str(path))
        if idx is None:
            return
        t = self.tracks[idx]
        t.title = meta.get("title") or t.title
        t.artist = meta.get("artist", "")
        t.album = meta.get("album", "")
        t.duration = float(meta.get("duration", 0.0) or 0.0)
        # 200ms 内的批量结果合并成一次 changed：列表只重建一次，而不是每首一次
        self._meta_dirty = True
        if not self._meta_timer.isActive():
            self._meta_timer.start()

    def flush_meta(self):
        """把挂起的元数据刷新立刻发出去（需要即时刷新时调用）。"""
        if self._meta_timer.isActive():
            self._meta_timer.stop()
        self._flush_meta()

    def _flush_meta(self):
        if self._meta_dirty:
            self._meta_dirty = False
            self.changed.emit()

    # ---------------- 导航 ----------------
    def set_current(self, idx):
        if 0 <= idx < len(self.tracks) and idx != self.current:
            self.current = idx
            self.current_changed.emit(idx)

    def set_loop_mode(self, mode):
        """0=顺序播放 1=单曲循环 2=列表循环 3=随机播放。"""
        m = max(0, min(3, int(mode)))
        if m != self.loop_mode:
            self.loop_mode = m
            self._shuffle_hist.clear()
            self.changed.emit()

    def _random_index(self):
        """随机取一个与当前不同的索引（列表只有一首时返回 0）。"""
        n = len(self.tracks)
        if n <= 1:
            return 0 if n else -1
        i = self.current
        j = i
        while j == i:
            j = random.randrange(n)
        return j

    def manual_next(self):
        n = len(self.tracks)
        if not n:
            return -1
        if self.loop_mode == self.MODE_SHUFFLE:
            nxt = self._random_index()
            if self.current >= 0:
                self._shuffle_hist.append(self.current)
            return nxt
        return (self.current + 1) % n

    def manual_prev(self):
        n = len(self.tracks)
        if not n:
            return -1
        if self.loop_mode == self.MODE_SHUFFLE:
            if self._shuffle_hist:               # 随机模式下优先回退到随机历史
                return self._shuffle_hist.pop()
            return self._random_index()
        return (self.current - 1) % n

    def auto_next_index(self):
        """自然播完后的下一首；-1 表示整列表结束（顺序播放到尾部）。"""
        n = len(self.tracks)
        if not n:
            return -1
        i = self.current
        if i < 0:
            return 0
        m = self.loop_mode
        if m == self.MODE_REPEAT_ONE:
            return i
        if m == self.MODE_SHUFFLE:
            # 自动播完也是在"随机前进"，同样要把当前曲目记进历史，
            # 否则播完一首后按"上一首"回不到刚才那首。
            if i >= 0:
                self._shuffle_hist.append(i)
            return self._random_index()
        j = (i + 1) % n
        if j == 0 and m == self.MODE_SEQUENCE:
            return -1
        return j

    # ---------------- 换带判定 ----------------
    def needs_eject(self, old_idx, new_idx):
        """不同专辑或不同文件夹 → 需要"拔出再插入"的换带动画。"""
        if not self.tracks or new_idx < 0:
            return False
        if old_idx < 0:
            return True          # 首次上带：直接走插入动画
        a, b = self.tracks[old_idx], self.tracks[new_idx]
        ka = (a.album.strip().lower(), os.path.dirname(a.path))
        kb = (b.album.strip().lower(), os.path.dirname(b.path))
        album_differs = bool(ka[0]) and bool(kb[0]) and ka[0] != kb[0]
        folder_differs = ka[1] != kb[1]
        return album_differs or folder_differs
