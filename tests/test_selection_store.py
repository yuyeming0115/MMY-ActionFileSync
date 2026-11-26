"""勾选状态仓库的单元测试（不需要界面，跑得很快）。"""

from __future__ import annotations

import unittest

from models.selection_store import ALL, NONE, PARTIAL, SelectionStore

A1, A2, B1 = "SE/attack/0001.png", "SE/attack/0002.png", "NW/idle/0001.png"


class SelectionStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = SelectionStore()
        self.store.set_eligible({A1, A2, B1})

    def test_only_eligible_paths_can_be_selected(self) -> None:
        self.store.replace({A1, "not/transferable.png"})
        self.assertEqual(self.store.paths, {A1})
        self.store.add({"another/one.png"})
        self.assertEqual(self.store.paths, {A1})

    def test_new_eligible_range_drops_old_selection(self) -> None:
        """重新扫描后，不能再传输的文件要自动从勾选里去掉。"""
        self.store.replace({A1, B1})
        self.store.set_eligible({A1})
        self.assertEqual(self.store.paths, {A1})

    def test_add_remove_clear(self) -> None:
        self.store.add({A1})
        self.store.add({A2})
        self.assertEqual(self.store.paths, {A1, A2})
        self.store.remove({A1, "never/selected.png"})
        self.assertEqual(self.store.paths, {A2})
        self.store.clear()
        self.assertEqual(self.store.count, 0)
        # 清空勾选不影响可勾选范围
        self.assertEqual(self.store.eligible, {A1, A2, B1})

    def test_toggle_selects_all_then_clears_all(self) -> None:
        self.store.add({A1})
        self.store.toggle({A1, A2})  # 只勾了一部分 -> 全勾上
        self.assertEqual(self.store.paths, {A1, A2})
        self.store.toggle({A1, A2})  # 已经全勾了 -> 全取消
        self.assertEqual(self.store.paths, set())

    def test_state_of_group(self) -> None:
        attack = [A1, A2]
        self.assertEqual(self.store.state_of(attack), NONE)
        self.store.add({A1})
        self.assertEqual(self.store.state_of(attack), PARTIAL)
        self.store.add({A2})
        self.assertEqual(self.store.state_of(attack), ALL)
        self.assertEqual(self.store.state_of([]), NONE)
        self.assertEqual(self.store.count_in(attack), 2)
        self.assertTrue(self.store.contains(A1))
        self.assertFalse(self.store.contains(B1))

    def test_paths_returns_a_copy(self) -> None:
        """改 paths 返回的副本，不能影响仓库里的真实数据。"""
        self.store.add({A1})
        copy = self.store.paths
        copy.add(B1)
        self.assertEqual(self.store.paths, {A1})

    def test_single_string_is_one_path(self) -> None:
        """误传单个字符串时，当作一个路径，而不是拆成一个个字母。"""
        self.store.add(A1)
        self.assertEqual(self.store.paths, {A1})


if __name__ == "__main__":
    unittest.main()
