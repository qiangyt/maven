import unittest

from tools.maven_version import compare_maven_versions


class VersionOrderTests(unittest.TestCase):
    def test_maven_order(self) -> None:
        cases = [
            # 防止把版本段按字符串比较：第二段 9 必须小于 10。
            ("0.9.11", "0.10.0", -1),
            # 防止把版本段按字符串比较：第二段 10 必须大于 9。
            ("1.10", "1.9", 1),
            # Maven 会补齐末尾的零数字段，所以缺少的补版段不能改变顺序。
            ("1.0", "1.0.0", 0),
            # rc 是预发 qualifier，必须排在正式版之前。
            ("1.0-rc1", "1.0", -1),
            # sp 在 Maven 中排在正式版之后（计划原值有误，已按实测修正）。
            ("1.0-sp", "1.0", 1),
            # 未列入特殊顺序的 qualifier 按字母顺序比较。
            ("1.0-alpha", "1.0-beta", -1),
            # beta 是预发 qualifier，必须排在正式版之前。
            ("1.0-beta", "1.0", -1),
            # SNAPSHOT 是预发 qualifier，必须排在正式版之前。
            ("1.0.0-SNAPSHOT", "1.0.0", -1),
            # 连字符分隔的 wx 后缀仍按数字段比较：2 必须小于 10。
            ("1.4.3-wx.2", "1.4.3-wx.10", -1),
            # 同名字母 qualifier 后的数字按数值比较：1 必须小于 2。
            ("1.0.0-alpha1", "1.0.0-alpha2", -1),
            # 防止按字符串比较：alpha10 必须大于 alpha2。
            ("1.0.0-alpha10", "1.0.0-alpha2", 1),
            # Maven 会补齐末尾的零数字段，所以多出的零数字段不能改变顺序。
            ("1.0.0.1", "1.0.0", 1),
            # 未知 qualifier 在 Maven 中排在正式版之后（计划原值有误，已按实测修正）。
            ("1.0.0-unknown", "1.0.0", 1),
            # 数字段会去掉前导零；非零数字段仍排在正式版之后。
            ("1.0.0-01", "1.0.0", 1),
            # 加号构建信息也参与比较：java5 必须小于 java6。
            ("1.0.0+java5", "1.0.0+java6", -1),
            # Final 与正式版等价，大小写不参与排序。
            ("1.0.0.Final", "1.0.0", 0),
            # 防止把首位数字按字符串比较：2 必须小于 10。
            ("2.0.0", "10.0.0", -1),
        ]
        for left, right, expected in cases:
            with self.subTest(left=left, right=right):
                self.assertEqual(compare_maven_versions(left, right), expected)

    def test_qualifier_order_is_consistent(self) -> None:
        cases = [
            # Final 与无 qualifier 等价，因此 sp 也必须排在 Final 之后。
            ("1.0-sp", "1.0.0.Final", 1),
            # Final 与无 qualifier 等价，因此 unknown 也必须排在 Final 之后。
            ("1.0.0-unknown", "1.0.0.Final", 1),
            # 已知预发 qualifier 同样必须排在 Final 之前。
            ("1.0-alpha", "1.0.0.Final", -1),
        ]
        for left, right, expected in cases:
            with self.subTest(left=left, right=right):
                self.assertEqual(compare_maven_versions(left, right), expected)

    def test_point_qualifier_and_single_letter_shapes(self) -> None:
        """按 Maven 3.9.16（MNG-7644）基线验证点号/连字符/字母/数字过渡形状。"""
        cases = [
            # Finding 7 反例（3.8.6 与 3.9.16 结果相反）：
            # 3.9.16 规范化：1.a -> 1-a（未知 qualifier 7-a），1.0-alpha1 -> 1-alpha-1（0），故 1.a > 1.0-alpha1。
            ("1.a", "1.0-alpha1", 1),
            ("1.0-alpha1", "1.a", -1),
            # 3.9.16 规范化：1.0-sp1 -> 1-sp-1（6），1.0.a1 -> 1-alpha-1（0），故 1.0-sp1 > 1.0.a1。
            ("1.0-sp1", "1.0.a1", 1),
            ("1.0.a1", "1.0-sp1", -1),
            # MNG-7644：current 非空时字母→数字过渡及尾段非数字均先建子列表，
            # 因此点号后的字母/字母+数字段与连字符写法等价。
            ("1.a2", "1-a2", 0),
            ("1-a2", "1.a2", 0),
            ("1-a", "1.a", 0),
            ("1-a", "1.z", -1),
            ("1.z", "1-a2", 1),
            ("1.z", "1-z", 0),
            ("1.a", "1-b2", 1),
            ("1.b2", "1-b2", 0),
            ("1.m2", "1-m2", 0),
            ("1.a10", "1-a10", 0),
            ("1.0.alpha1", "1.0-alpha1", 0),
            ("1.0.a1", "1.0-alpha1", 0),
            ("1.0.sp1", "1.0-sp1", 0),
            ("1.0sp1", "1.0-sp1", 0),
            ("1.0-a1", "1.0.a1", 0),
            # 字母+数字段仍按数值比较：a1 < a2 < a10。
            ("1.0.a1", "1.0.a2", -1),
            ("1.0.a2", "1.0.a10", -1),
            ("1.0-alpha1", "1.0.alpha2", -1),
            # 中间非数字后紧跟点号或连字符时，该非数字仍留在父列表（仅字母→数字过渡和尾段建子列表）。
            ("1.a.1", "1-a.1", -1),
            ("1.a.b", "1-a.b", -1),
            ("1.a-1", "1-a-1", -1),
            # 防止尾段嵌套吞掉 ga.1 数字段：正式版必须排在带数字的连字符子列表之前。
            ("1.0", "1.0.0-ga.1", -1),
            ("1.0", "1.0.0-0.1", -1),
        ]
        for left, right, expected in cases:
            with self.subTest(left=left, right=right):
                self.assertEqual(compare_maven_versions(left, right), expected)

    def test_build_metadata_follows_maven_order(self) -> None:
        # 构建元数据按 Maven 排在正式版之后。
        self.assertEqual(compare_maven_versions("1.0.0+java5", "1.0.0"), 1)

    def test_invalid_version(self) -> None:
        # 空字符串无法解析为版本，必须报错而不是返回默认排序。
        with self.assertRaises(ValueError):
            compare_maven_versions("", "1.0")
        # 右参为空同样必须报错。
        with self.assertRaises(ValueError):
            compare_maven_versions("1.0", "")
        # 非字符串（None/整数）必须报错，禁止隐式转换出默认排序。
        with self.assertRaises(ValueError):
            compare_maven_versions(None, "1.0")
        with self.assertRaises(ValueError):
            compare_maven_versions(1, "1.0")


if __name__ == "__main__":
    unittest.main()
